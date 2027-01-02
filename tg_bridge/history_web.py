"""WeChat-authentic `49/19` Combined Chat History Mini App & signed web viewer controller.

Provides:
- `GET /history/{hid}` — CSP-hardened WeChat-authentic Mini App / browser viewer shell (`history.html`)
- `POST /history/{hid}/data` — Owner-authenticated (`initData` / `sig` / `ticket`) JSON payload with
  resolved sender `wxid`, remarks (`昵称 (备注)`), WeCom `@公司` stem matching, date span & single/multi-day
  timestamps, nested history tree, and reader URLs
- `GET /history/{hid}/avatar/{key}` — Ticket-authenticated sender avatar proxy (`head_image.db`, contact URL,
  or XML `<sourceheadurl>`)
- `GET /history/{hid}/item/{item_id}/media` — Ticket-authenticated sub-item media proxy supporting WXGF
  transcoding, image thumbnails/lightboxes, HTTP `206 Partial Content` Range video streaming, and file downloads
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import re
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

import httpx
from aiohttp import web

from .cards import identify_link_source
from .client import WeChatdError
from .emojis import convert_wechat_emojis
from .formatting import enrich_link_metadata, localize_chat_history_text, localize_chat_history_title
from .media import (
    MediaConversionError,
    decrypt_wechat_emoticon_aes,
    probe_sticker_image,
    sniff_sticker_format,
    tg_sticker_to_png_or_gif,
    transcode_wxgf_to_png_or_gif,
)
from .social import clean_tracking_url
from .system_avatars import render_builtin_system_avatar
from .webapp.auth import (
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    verify_handoff_ticket,
    verify_init_data,
)
from .webapp.net import _fetch_public_bytes, _safe_http_url, stream_public_http

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

HISTORY_PREFIX = "h_"
TZ_CST = timezone(timedelta(hours=8))

_HID_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")
_ITEM_ID_RE = re.compile(r"^\d+(?:_\d+){0,4}$")
_AVATAR_KEY_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,96}$")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'，。！？、；：（）【】《》“”‘’]+")
_URL_TRIM_TAIL = ".,;!?)]}"

_FULL_DT_RE = re.compile(
    r"^\s*(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})\s*日?"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?\s*$"
)
_MD_DT_RE = re.compile(
    r"^\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$"
)

_HISTORY_HTML_PATH = Path(__file__).resolve().parent / "web" / "history.html"
_HISTORY_HTML_BYTES: bytes | None = None

_KIND_NORMALIZE: dict[str, str] = {
    "video_channel": "channels",
    "channels": "channels",
    "channels_live": "channels_live",
    "card": "contact_card",
    "contact_card": "contact_card",
    "miniprogram": "mini_program",
    "mini_program": "mini_program",
}

_KIND_LABELS_ZH: dict[str, str] = {
    "image": "图片",
    "voice": "语音",
    "video": "视频",
    "link": "链接",
    "location": "位置",
    "music": "音乐",
    "file": "文件",
    "contact_card": "名片",
    "chat_history": "聊天记录",
    "mini_program": "小程序",
    "note": "收藏笔记",
    "channels": "视频号",
    "channels_live": "视频号直播",
    "sticker": "动画表情",
}


def _is_group_wxid(wxid: str) -> bool:
    s = (wxid or "").strip().lower()
    return s.endswith(("@chatroom", "@im.chatroom"))


def load_history_html_bytes() -> bytes:
    global _HISTORY_HTML_BYTES
    if _HISTORY_HTML_BYTES is None:
        _HISTORY_HTML_BYTES = _HISTORY_HTML_PATH.read_bytes()
    return _HISTORY_HTML_BYTES


def make_history_sig(hid: str, bot_token: str, *, salt: str = "") -> str:
    key_material = f"{bot_token}:{salt}" if salt else bot_token
    secret = hmac.new(b"HistoryLink", key_material.encode(), hashlib.sha256).digest()
    return hmac.new(secret, hid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_history_sig(sig: str, hid: str, bot_token: str, *, salt: str = "") -> bool:
    if not sig or not hid or not bot_token:
        return False
    return hmac.compare_digest(make_history_sig(hid, bot_token, salt=salt), sig)


def _extract_wxgf_payload(raw: bytes, mime: str = "") -> bytes | None:
    if len(raw) >= 5 and raw[:4] == b"wxgf":
        return raw
    if len(raw) >= 9 and raw[1:5] == b"wxgf":
        return raw[1:]
    norm_mime = (mime or "").split(";", 1)[0].strip().lower()
    if norm_mime in ("image/wxgf", "image/x-wxgf") and raw:
        return raw
    return None


def _sniff_image_mime(raw: bytes, fallback: str = "image/jpeg") -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"BM"):
        return "image/bmp"
    if raw.startswith(b"wxgf") or (len(raw) >= 9 and raw[1:5] == b"wxgf"):
        return "image/x-wxgf"
    fb = (fallback or "").split(";", 1)[0].strip().lower()
    return fb if fb.startswith("image/") else "image/jpeg"


def _cached_binary_response(
    request: web.Request,
    raw: bytes,
    content_type: str,
    *,
    cache_control: str = "private, max-age=300",
) -> web.Response:
    etag = f'"{hashlib.sha256(raw).hexdigest()[:20]}"'
    inm = (request.headers.get("If-None-Match") or "").strip()
    headers = {
        "Cache-Control": cache_control,
        "ETag": etag,
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    if inm and (inm == etag or etag in [x.strip() for x in inm.split(",")]):
        return web.Response(status=304, headers=headers)
    if request.method == "HEAD":
        headers["Content-Length"] = str(len(raw))
        headers["Content-Type"] = content_type
        return web.Response(status=200, headers=headers)
    return web.Response(body=raw, content_type=content_type, headers=headers)


def _parse_item_timestamp(item: dict[str, Any], *, anchor_year: int) -> int:
    raw_ts = item.get("timestamp")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        ts_i = int(raw_ts)
        if 946_684_800 <= ts_i < 4_102_444_800:
            return ts_i

    raw_s = str(item.get("time") or "").strip()
    if not raw_s:
        return 0
    if m := _FULL_DT_RE.match(raw_s):
        try:
            dt = datetime(
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3)),
                int(m.group(4) or 0),
                int(m.group(5) or 0),
                int(m.group(6) or 0),
                tzinfo=TZ_CST,
            )
            return int(dt.timestamp())
        except ValueError:
            return 0
    if m := _MD_DT_RE.match(raw_s):
        try:
            dt = datetime(
                anchor_year,
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3)),
                int(m.group(4)),
                int(m.group(5) or 0),
                tzinfo=TZ_CST,
            )
            return int(dt.timestamp())
        except ValueError:
            return 0
    return 0


def compute_history_dates(
    items: list[dict[str, Any]],
    *,
    anchor_ts: int = 0,
) -> tuple[str, bool, bool, list[int]]:
    """Compute `(date_text, is_multi_day, is_cross_year, per_item_unix_ts)` in CST (`UTC+8`)."""
    if anchor_ts >= 946_684_800:
        anchor_year = datetime.fromtimestamp(anchor_ts, tz=TZ_CST).year
    else:
        anchor_year = datetime.now(tz=TZ_CST).year
        for it in items:
            if isinstance(it, dict):
                m_full = _FULL_DT_RE.match(str(it.get("time") or ""))
                if m_full:
                    anchor_year = int(m_full.group(1))
                    break

    ts_list: list[int] = []
    dates: list[date] = []
    for it in items:
        ts = _parse_item_timestamp(it, anchor_year=anchor_year) if isinstance(it, dict) else 0
        ts_list.append(ts)
        if ts > 0:
            dates.append(datetime.fromtimestamp(ts, tz=TZ_CST).date())

    if not dates:
        return "", False, False, ts_list

    min_d = min(dates)
    max_d = max(dates)
    if min_d == max_d:
        return f"{min_d.year}年{min_d.month}月{min_d.day}日", False, False, ts_list

    date_text = f"{min_d.year}年{min_d.month}月{min_d.day}日 至 {max_d.year}年{max_d.month}月{max_d.day}日"
    return date_text, True, (min_d.year != max_d.year), ts_list


def format_history_item_time(
    ts: int,
    raw_time: str,
    *,
    multi_day: bool,
    cross_year: bool,
) -> str:
    if ts > 0:
        dt = datetime.fromtimestamp(ts, tz=TZ_CST)
        hm = f"{dt.hour:02d}:{dt.minute:02d}"
        if not multi_day:
            return hm
        if cross_year:
            return f"{dt.year}年{dt.month}月{dt.day}日 {hm}"
        return f"{dt.month}月{dt.day}日 {hm}"
    return (raw_time or "").strip()


def normalize_history_item_kind(raw_type: str) -> str:
    t = (raw_type or "text").strip().lower() or "text"
    return _KIND_NORMALIZE.get(t, t)


def extract_inline_urls(text: str) -> list[str]:
    out: list[str] = []
    for m in _URL_IN_TEXT_RE.finditer(text or ""):
        u = m.group(0).rstrip(_URL_TRIM_TAIL)
        if u.startswith(("http://", "https://")) and u not in out:
            out.append(u)
    return out


def _content_disposition_attachment(filename: str) -> str:
    clean = Path(filename or "attachment.bin").name.replace('"', "_").replace("\r", "").replace("\n", "")
    ascii_fb = "".join(ch if 32 <= ord(ch) < 127 and ch not in '\\";' else "_" for ch in clean) or "file.bin"
    utf8_enc = quote(clean, safe="")
    return f"attachment; filename=\"{ascii_fb}\"; filename*=UTF-8''{utf8_enc}"


_HISTORY_AVATAR_CACHE_MAX_ITEMS = 256
_HISTORY_AVATAR_CACHE_MAX_BYTES = 4 * 1024 * 1024


class HistoryWebController:
    """Hosts `/history/{hid}*` Mini App & streaming media/avatar routes on `ReaderServer`."""

    def __init__(
        self,
        core: BridgeCore,
        *,
        public_url: str = "",
        web_app_name: str = "",
    ) -> None:
        self.core = core
        self.base_url = (public_url or "").strip().rstrip("/")
        self.app_name = (web_app_name or "").strip().strip("/")
        path_part = urlsplit(self.base_url).path.rstrip("/") if self.base_url else ""
        self.prefix = path_part if path_part and path_part != "/" else ""

        # Per-history allowlists: hid -> (allowed_avatar_keys, allowed_items_meta)
        # allowed_items_meta: item_id -> {"kind", "title", "wx_msg", "ext_url"}
        self._allowed: OrderedDict[str, tuple[set[str], dict[str, dict[str, str]]]] = OrderedDict()
        self._ext_avatar_urls: OrderedDict[str, str] = OrderedDict()
        self._avatar_cache: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._avatar_cache_bytes = 0
        self._media_cache: OrderedDict[tuple[str, str, str], tuple[bytes, str, float]] = OrderedDict()
        self._media_cache_bytes = 0
        self._build_inflight: dict[str, asyncio.Task[tuple[dict[str, Any] | None, Exception | None]]] = {}

    @property
    def bot_token(self) -> str:
        return self.core.config.tg_bot_token

    @property
    def _sig_salt(self) -> str:
        store = getattr(self.core, "store", None)
        fn = getattr(store, "get_history_sig_salt", None)
        return str(fn() or "") if callable(fn) else ""

    def register_routes(self, app: web.Application) -> None:
        prefixes = [self.prefix] if self.prefix else [""]
        if self.prefix:
            prefixes.append("")
        for p in prefixes:
            app.router.add_get(f"{p}/history/{{hid}}", self.handle_page)
            app.router.add_post(f"{p}/history/{{hid}}/data", self.handle_data)
            app.router.add_get(f"{p}/history/{{hid}}/avatar/{{key}}", self.handle_avatar)
            app.router.add_get(f"{p}/history/{{hid}}/item/{{item_id}}/media", self.handle_item_media)

    async def close(self) -> None:
        tasks = list(self._build_inflight.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._build_inflight.clear()
        self._avatar_cache.clear()
        self._avatar_cache_bytes = 0
        self._media_cache.clear()
        self._media_cache_bytes = 0

    def _store_avatar_cache(self, key: str, raw: bytes, mime: str, *, expires_at: float) -> None:
        if prev := self._avatar_cache.pop(key, None):
            self._avatar_cache_bytes = max(0, self._avatar_cache_bytes - len(prev[0]))
        if not raw or len(raw) > _HISTORY_AVATAR_CACHE_MAX_BYTES:
            return
        self._avatar_cache[key] = (raw, mime, expires_at)
        self._avatar_cache_bytes += len(raw)
        while (
            len(self._avatar_cache) > _HISTORY_AVATAR_CACHE_MAX_ITEMS
            or self._avatar_cache_bytes > _HISTORY_AVATAR_CACHE_MAX_BYTES
        ):
            _, evicted = self._avatar_cache.popitem(last=False)
            self._avatar_cache_bytes = max(0, self._avatar_cache_bytes - len(evicted[0]))

    def prune_expired_caches(self, *, now: float | None = None) -> int:
        """Evict expired avatar and media cache entries immediately to free heap memory."""
        ts = time.monotonic() if now is None else float(now)
        removed = 0
        for key, entry in list(self._avatar_cache.items()):
            if ts >= entry[2]:
                self._avatar_cache.pop(key, None)
                self._avatar_cache_bytes = max(0, self._avatar_cache_bytes - len(entry[0]))
                removed += 1
        for key, entry in list(self._media_cache.items()):
            if ts >= entry[2]:
                self._media_cache.pop(key, None)
                self._media_cache_bytes = max(0, self._media_cache_bytes - len(entry[0]))
                removed += 1
        return removed

    def history_link(self, hid: str, *, bot_username: str = "", signed: bool = False) -> str | None:
        if not self.base_url or not hid:
            return None
        bot_clean = (bot_username or "").strip().lstrip("@")
        if not signed and self.app_name and bot_clean:
            return f"https://t.me/{bot_clean}/{quote(self.app_name)}?startapp={HISTORY_PREFIX}{hid}"
        if self.bot_token:
            sig = make_history_sig(hid, self.bot_token, salt=self._sig_salt)
            return f"{self.base_url}/history/{quote(hid)}?sig={sig}"
        return f"{self.base_url}/history/{quote(hid)}"

    def reader_page_url(self, target_url: str) -> str:
        reader = getattr(self.core, "reader", None)
        if reader is not None and hasattr(reader, "reader_page_url"):
            return reader.reader_page_url(target_url, back=True)
        clean = clean_tracking_url(target_url) or (target_url or "").strip()
        if not clean.startswith(("http://", "https://")):
            return ""
        aid = self.core.store.article_id(clean)
        return f"{self.prefix}/read/{aid}"

    def render_shell(self, hid: str, *, sig: str = "") -> web.Response:
        safe_hid = hid if _HID_RE.fullmatch(hid or "") else ""
        return render_miniapp_shell(
            load_history_html_bytes(),
            {"base": self.prefix, "hid": safe_hid, "sig": sig},
            allow_media=True,
        )

    async def handle_page(self, request: web.Request) -> web.Response:
        hid = request.match_info.get("hid", "")
        if not _HID_RE.fullmatch(hid):
            return web.Response(status=404, text="Not Found")
        if self.core.store.get_history_record(hid) is None:
            return web.Response(status=404, text="History Not Found")
        return self.render_shell(hid, sig=request.query.get("sig", ""))

    def _authorize(
        self,
        hid: str,
        *,
        init_data: str = "",
        ticket: str = "",
        sig: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        if not _HID_RE.fullmatch(hid or ""):
            return None, "聊天记录链接无效"
        record = self.core.store.get_history_record(hid)
        if record is None:
            return None, "聊天记录不存在或已过期"

        bot_token = self.bot_token
        if not bot_token:
            return record, ""

        salt = self._sig_salt
        owner_id = self.core.store.owner
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not owner_id or int(uid) != int(owner_id):
                    return None, "只有桥接账号本人可以查看聊天记录"
                return record, ""
            if not (ticket and verify_handoff_ticket(ticket, f"h:{hid}", bot_token, salt=salt)) and not (
                sig and verify_history_sig(sig, hid, bot_token, salt=salt)
            ):
                return None, "Telegram 身份校验失败，请从机器人消息重新打开"
            return record, ""

        if ticket and verify_handoff_ticket(ticket, f"h:{hid}", bot_token, salt=salt):
            return record, ""
        if sig and verify_history_sig(sig, hid, bot_token, salt=salt):
            return record, ""
        return None, "请从 Telegram 机器人消息中的按钮打开聊天记录"

    def _stable_ticket(self, hid: str, incoming: str = "") -> str:
        tok = self.bot_token or "local-dev-token"
        return make_stable_handoff_ticket(f"h:{hid}", tok, incoming, salt=self._sig_salt)

    def _register_ext_avatar(self, raw_url: str, *, key: str | None = None) -> str:
        clean = _safe_http_url(raw_url)
        if not clean:
            return ""
        slot = key or ("u_" + hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16])
        self._ext_avatar_urls[slot] = clean
        self._ext_avatar_urls.move_to_end(slot)
        while len(self._ext_avatar_urls) > 512:
            self._ext_avatar_urls.popitem(last=False)
        return slot

    def _remember_allowed(
        self,
        hid: str,
        avatars: set[str],
        item_media: dict[str, dict[str, str]],
    ) -> None:
        self._allowed[hid] = (set(avatars), dict(item_media))
        self._allowed.move_to_end(hid)
        while len(self._allowed) > 128:
            self._allowed.popitem(last=False)

    async def _resolve_senders(
        self,
        wx_thread: str,
        unresolved_names: set[str],
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str], str]:
        """Resolve `(name_to_wxid, wxid_to_remark, wxid_to_group_avatar_url, self_wxid)`."""
        await self.core.refresh_contacts_if_empty()
        self_id = (self.core.moments.self_wxid or "").strip()
        self_nick = (self.core.moments.self_nickname or "").strip()
        if not self_id:
            with contextlib.suppress(Exception):
                st = await self.core.wechat.status()
                self_id = str(st.get("self_wxid") or "").strip()
                self_nick = self_nick or str(st.get("self_nickname") or "").strip()

        remark_map: dict[str, str] = {}
        for cid, c in self.core._contacts.items():
            rem = convert_wechat_emojis(str(c.get("remark") or "").strip())
            if rem:
                remark_map[cid] = rem

        group_member_avatars: dict[str, str] = {}
        group_candidates: dict[str, list[str]] = {}
        if _is_group_wxid(wx_thread):
            members = await self.core.get_group_members(wx_thread)
            for m in members:
                mid = str(m.get("wxid") or "").strip()
                if not mid:
                    continue
                mav = str(m.get("avatar_url") or "").strip()
                if mav.startswith(("http://", "https://")):
                    group_member_avatars[mid] = mav
                for raw_key in (m.get("display_name"), m.get("nickname"), remark_map.get(mid, "")):
                    k = convert_wechat_emojis(str(raw_key or "").strip())
                    if k:
                        lst = group_candidates.setdefault(k, [])
                        if mid not in lst:
                            lst.append(mid)

        # Build global contact lookup tables (exact name & WeCom stem)
        exact_contacts: dict[str, list[str]] = {}
        wecom_by_stem_org: dict[tuple[str, str], list[str]] = {}
        wecom_by_stem: dict[str, list[str]] = {}
        for cid, c in self.core._contacts.items():
            if not cid or c.get("is_group"):
                continue
            nick = convert_wechat_emojis(str(c.get("nickname") or "").strip())
            rem = remark_map.get(cid, "")
            alias = str(c.get("alias") or "").strip()
            org = convert_wechat_emojis(str(c.get("organization") or "").strip())
            is_wecom = bool(c.get("is_wecom") or cid.endswith("@openim"))
            for key in (rem, nick, alias):
                if key:
                    lst = exact_contacts.setdefault(key, [])
                    if cid not in lst:
                        lst.append(cid)
            if is_wecom:
                for stem in (rem, nick):
                    if stem:
                        lst_s = wecom_by_stem.setdefault(stem, [])
                        if cid not in lst_s:
                            lst_s.append(cid)
                        if org:
                            lst_so = wecom_by_stem_org.setdefault((stem, org), [])
                            if cid not in lst_so:
                                lst_so.append(cid)

        name_to_wxid: dict[str, str] = {}
        for name in unresolved_names:
            if not name:
                continue
            if self_id and name in ("我", self_nick, self_id):
                name_to_wxid[name] = self_id
                continue
            g_hits = group_candidates.get(name, [])
            if len(g_hits) == 1:
                name_to_wxid[name] = g_hits[0]
                continue
            c_hits = exact_contacts.get(name, [])
            if len(c_hits) == 1:
                name_to_wxid[name] = c_hits[0]
                continue
            if "@" in name:
                stem, org_part = name.rsplit("@", 1)
                stem = stem.strip()
                org_part = org_part.strip()
                if stem:
                    so_hits = wecom_by_stem_org.get((stem, org_part), [])
                    if len(so_hits) == 1:
                        name_to_wxid[name] = so_hits[0]
                        continue
                    ws_hits = wecom_by_stem.get(stem, [])
                    if len(ws_hits) == 1:
                        name_to_wxid[name] = ws_hits[0]
                        continue
                    stem_hits = exact_contacts.get(stem, [])
                    if len(stem_hits) == 1:
                        name_to_wxid[name] = stem_hits[0]

        return name_to_wxid, remark_map, group_member_avatars, self_id

    async def _build_payload(self, record: dict[str, Any], ticket: str) -> dict[str, Any]:
        hid = str(record["id"])
        wx_msg = str(record.get("wx_msg") or "").strip()
        wx_thread = str(record.get("wx_thread") or "").strip()
        wx_server = str(record.get("wx_server") or "").strip()
        anchor_ts = int(record.get("created_at") or 0)

        ch: dict[str, Any] = record.get("chat_history") if isinstance(record.get("chat_history"), dict) else {}
        if wx_thread and (wx_msg or wx_server):
            with contextlib.suppress(Exception):
                live_msg = await self.core.wechat.get_message_item(
                    wx_thread, msg_uid=wx_msg, svr_id=wx_server
                )
                if isinstance(live_msg, dict):
                    live_uid = str(live_msg.get("msg_uid") or "").strip()
                    if live_uid:
                        wx_msg = live_uid
                    if isinstance(live_msg.get("chat_history"), dict):
                        live_ch = live_msg["chat_history"]
                        if live_ch.get("items"):
                            ch = live_ch
                    if not anchor_ts and live_msg.get("create_time"):
                        anchor_ts = int(live_msg["create_time"])

        raw_items = ch.get("items") if isinstance(ch.get("items"), list) else []
        title = localize_chat_history_title(convert_wechat_emojis(str(ch.get("title") or "聊天记录").strip()))
        desc = localize_chat_history_text(convert_wechat_emojis(str(ch.get("desc") or "").strip()))

        unresolved_names: set[str] = set()
        link_enrich_urls: list[str] = []

        def _collect(nodes: list[Any]) -> None:
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                if not str(node.get("sender_id") or "").strip():
                    s_clean = convert_wechat_emojis(str(node.get("sender") or "").strip())
                    if s_clean:
                        unresolved_names.add(s_clean)
                if normalize_history_item_kind(str(node.get("type") or "text")) == "link":
                    lu = str(node.get("url") or "").strip()
                    if lu.startswith(("http://", "https://")) and lu not in link_enrich_urls:
                        has_thumb = bool(
                            node.get("has_local_thumb")
                            or str(node.get("thumb_url") or "").strip().startswith(("http://", "https://"))
                            or str(node.get("cdn_thumb_url") or "").strip().startswith(("http://", "https://"))
                        )
                        src_n = str(node.get("source_name") or "").strip()
                        lhost = (urlsplit(lu).hostname or "").lower()
                        is_oa_cand = bool(
                            "mp.weixin.qq.com" in lhost
                            or str(node.get("source_wxid") or "").strip().startswith("gh_")
                            or str(node.get("app_name") or "").strip() == "微信公众号"
                        )
                        need_src = is_oa_cand and (not src_n or src_n == "微信公众号")
                        if not has_thumb or need_src:
                            link_enrich_urls.append(lu)
                nested = node.get("nested_items")
                if isinstance(nested, list) and nested:
                    _collect(nested)

        _collect(raw_items)
        name_map, remark_map, group_avatars, self_id = await self._resolve_senders(wx_thread, unresolved_names)

        enriched_links: dict[str, dict[str, Any]] = {}
        uncached_enrich: list[str] = []
        for lu in link_enrich_urls:
            cached_art = self.core.store.get_cached_article(lu)
            if isinstance(cached_art, dict):
                enriched_links[lu] = cached_art
            elif len(uncached_enrich) < 6:
                uncached_enrich.append(lu)

        if uncached_enrich:
            sem = asyncio.Semaphore(4)

            async def _fetch_one(u: str) -> tuple[str, dict[str, Any] | None]:
                async with sem:
                    with contextlib.suppress(Exception):
                        return u, await enrich_link_metadata(
                            u,
                            store=self.core.store,
                            http_client=self.core.link_http_client,
                            timeout=3.5,
                        )
                    return u, None

            fetched_pairs = await asyncio.gather(*(_fetch_one(u) for u in uncached_enrich))
            for u, meta in fetched_pairs:
                if isinstance(meta, dict):
                    enriched_links[u] = meta

        allowed_avatars: set[str] = set()
        allowed_item_media: dict[str, dict[str, str]] = {}
        inline_urls: list[str] = []
        q_ticket = quote(ticket, safe="")

        def _format_sender(sender_raw: str, sender_id: str) -> str:
            if not sender_raw or not sender_id or sender_id == self_id or _is_group_wxid(sender_id):
                return sender_raw
            rem = remark_map.get(sender_id, "")
            if rem and rem != sender_raw and rem not in sender_raw:
                return f"{sender_raw} ({rem})"
            return sender_raw

        def _serialize_list(nodes: list[Any], *, prefix_id: str = "") -> tuple[list[dict[str, Any]], str, bool]:
            dict_nodes = [n for n in nodes if isinstance(n, dict)]
            date_text, multi_day, cross_year, ts_list = compute_history_dates(dict_nodes, anchor_ts=anchor_ts)
            out: list[dict[str, Any]] = []

            for idx, it in enumerate(dict_nodes):
                item_id = f"{prefix_id}_{idx}" if prefix_id else str(idx)
                kind = normalize_history_item_kind(str(it.get("type") or "text"))
                sender_raw = convert_wechat_emojis(str(it.get("sender") or "").strip())
                sender_id = str(it.get("sender_id") or "").strip() or name_map.get(sender_raw, "")
                sender_display = _format_sender(sender_raw, sender_id)

                raw_xml_avatar = str(it.get("avatar_url") or "").strip()
                avatar_url = ""
                if sender_id and not _is_group_wxid(sender_id) and _AVATAR_KEY_RE.fullmatch(sender_id):
                    allowed_avatars.add(sender_id)
                    if raw_xml_avatar.startswith(("http://", "https://")):
                        self._register_ext_avatar(raw_xml_avatar, key=f"fb:{sender_id}")
                    elif sender_id in group_avatars:
                        self._register_ext_avatar(group_avatars[sender_id], key=f"fb:{sender_id}")
                    avatar_url = (
                        f"{self.prefix}/history/{quote(hid)}/avatar/{quote(sender_id, safe='')}?ticket={q_ticket}"
                    )
                elif raw_xml_avatar.startswith(("http://", "https://")):
                    av_key = self._register_ext_avatar(raw_xml_avatar)
                    if av_key:
                        allowed_avatars.add(av_key)
                        avatar_url = f"{self.prefix}/history/{quote(hid)}/avatar/{av_key}?ticket={q_ticket}"

                time_text = format_history_item_time(
                    ts_list[idx] if idx < len(ts_list) else 0,
                    str(it.get("time") or ""),
                    multi_day=multi_day,
                    cross_year=cross_year,
                )

                raw_title = convert_wechat_emojis(str(it.get("title") or "").strip())
                raw_content = localize_chat_history_text(convert_wechat_emojis(str(it.get("content") or "").strip()))
                item_url = str(it.get("url") or "").strip()
                if not item_url.startswith(("http://", "https://")):
                    item_url = ""

                thumb_url = ""
                media_url = ""
                file_url = ""
                media_label = ""
                base_media = f"{self.prefix}/history/{quote(hid)}/item/{item_id}/media?ticket={q_ticket}"

                if kind == "image":
                    media_label = "图片"
                    cdn_data_url = str(it.get("cdn_data_url") or "").strip()
                    cdn_data_key = str(it.get("cdn_data_key") or "").strip()
                    cdn_thumb_url = str(it.get("cdn_thumb_url") or "").strip()
                    cdn_thumb_key = str(it.get("cdn_thumb_key") or "").strip()
                    has_cdn_img = cdn_data_url.startswith(("http://", "https://")) or cdn_thumb_url.startswith(
                        ("http://", "https://")
                    )
                    if wx_msg or has_cdn_img:
                        allowed_item_media[item_id] = {
                            "kind": "image",
                            "title": raw_title or "image.jpg",
                            "wx_msg": wx_msg,
                            "cdn_data_url": cdn_data_url,
                            "cdn_data_key": cdn_data_key,
                            "cdn_thumb_url": cdn_thumb_url,
                            "cdn_thumb_key": cdn_thumb_key,
                        }
                        thumb_url = f"{base_media}&variant=thumb"
                        media_url = f"{base_media}&variant=full"
                elif kind == "video":
                    media_label = "视频"
                    if wx_msg:
                        allowed_item_media[item_id] = {"kind": "video", "title": raw_title or "video.mp4", "wx_msg": wx_msg}
                        thumb_url = f"{base_media}&variant=thumb"
                        media_url = f"{base_media}&variant=full"
                elif kind == "file":
                    fname = raw_title or raw_content or "文件"
                    media_label = fname
                    if wx_msg:
                        allowed_item_media[item_id] = {"kind": "file", "title": fname, "wx_msg": wx_msg}
                        file_url = f"{base_media}&variant=full&dl=1"
                elif kind == "sticker":
                    media_label = "动画表情"
                    st_urls: list[str] = []
                    for u_field in ("cdn_url", "extern_url", "encrypt_url", "thumb_url", "sticker_url"):
                        cand_u = str(it.get(u_field) or "").strip()
                        if cand_u.startswith(("http://", "https://")) and cand_u not in st_urls:
                            st_urls.append(cand_u)
                    st_aes = str(
                        it.get("aes_key") or it.get("cdn_data_key") or it.get("cdn_thumb_key") or ""
                    ).strip()
                    st_md5 = str(it.get("md5") or "").strip().lower()
                    st_svr = str(it.get("from_svr_id") or "").strip()
                    if wx_msg or st_urls or st_md5 or st_svr:
                        allowed_item_media[item_id] = {
                            "kind": "sticker",
                            "title": "sticker.gif",
                            "wx_msg": wx_msg,
                            "ext_url": st_urls[0] if st_urls else "",
                            "cdn_urls": "\n".join(st_urls),
                            "aes_key": st_aes,
                            "md5": st_md5,
                            "from_svr_id": st_svr,
                        }
                        media_url = f"{base_media}&variant=full"
                elif kind == "channels":
                    media_label = "视频号"
                    cov_ext = str(it.get("cover_url") or "").strip()
                    if wx_msg or cov_ext.startswith(("http://", "https://")):
                        allowed_item_media[item_id] = {
                            "kind": "channels",
                            "title": "channels-cover.jpg",
                            "wx_msg": wx_msg,
                            "ext_url": cov_ext,
                        }
                        thumb_url = f"{base_media}&variant=thumb"

                link_is_oa: bool | None = None
                link_source_name = ""
                link_source_brand = ""
                if kind == "link":
                    emeta = enriched_links.get(item_url) or {}
                    src_wxid = str(it.get("source_wxid") or "").strip()
                    raw_src = convert_wechat_emojis(str(it.get("source_name") or "").strip())
                    raw_app = convert_wechat_emojis(str(it.get("app_name") or "").strip())
                    lhost = (urlsplit(item_url).hostname or "").lower() if item_url else ""
                    link_is_oa = bool(
                        "mp.weixin.qq.com" in lhost
                        or src_wxid.startswith("gh_")
                        or raw_app == "微信公众号"
                    )
                    if not raw_src or raw_src == "微信公众号":
                        em_acc = convert_wechat_emojis(str(emeta.get("account") or "").strip())
                        if em_acc:
                            raw_src = em_acc
                    link_src_info = identify_link_source(
                        {"url": item_url, "source_name": raw_src, "app_name": raw_app}
                    )
                    if link_is_oa:
                        link_source_brand = "wxmp"
                        link_source_name = raw_src or "微信公众号"
                    else:
                        link_source_brand = link_src_info.brand
                        link_source_name = link_src_info.label
                    if (not raw_content or raw_content == "[链接]" or raw_content == raw_title) and emeta.get(
                        "description"
                    ):
                        raw_content = convert_wechat_emojis(str(emeta["description"]).strip())
                    if not raw_title and emeta.get("title"):
                        raw_title = convert_wechat_emojis(str(emeta["title"]).strip())

                    ext_link_thumb = str(it.get("thumb_url") or emeta.get("cover") or "").strip()
                    if not ext_link_thumb.startswith(("http://", "https://")):
                        ext_link_thumb = ""
                    cdn_link_thumb = str(it.get("cdn_thumb_url") or "").strip()
                    if not cdn_link_thumb.startswith(("http://", "https://")):
                        cdn_link_thumb = ""
                    cdn_link_tkey = str(it.get("cdn_thumb_key") or "").strip()
                    has_local_thumb = bool(it.get("has_local_thumb"))
                    if ext_link_thumb or cdn_link_thumb or (wx_msg and has_local_thumb):
                        allowed_item_media[item_id] = {
                            "kind": "link",
                            "title": "link-thumb.jpg",
                            "wx_msg": wx_msg,
                            "ext_url": ext_link_thumb,
                            "cdn_thumb_url": cdn_link_thumb,
                            "cdn_thumb_key": cdn_link_tkey,
                            "has_local_thumb": "1" if has_local_thumb else "",
                        }
                        thumb_url = f"{base_media}&variant=thumb"

                if kind == "text":
                    body_text = raw_content or raw_title
                elif kind in _KIND_LABELS_ZH and not raw_content:
                    body_text = f"[{_KIND_LABELS_ZH[kind]}]"
                else:
                    body_text = raw_content

                if body_text:
                    inline_urls.extend(extract_inline_urls(body_text))

                file_ext = str(it.get("ext") or "").strip().lstrip(".")
                file_size = int(it["size"]) if isinstance(it.get("size"), int) and it["size"] > 0 else None
                dur_sec = (
                    int(it["duration_sec"])
                    if isinstance(it.get("duration_sec"), int) and it["duration_sec"] > 0
                    else None
                )

                entry: dict[str, Any] = {
                    "id": item_id,
                    "kind": kind,
                    "sender": sender_display,
                    "senderId": sender_id,
                    "avatarUrl": avatar_url,
                    "timeText": time_text,
                    "body": body_text,
                    "title": raw_title or (raw_content if kind == "file" else ""),
                    "text": raw_content,
                    "url": item_url,
                    "readerUrl": self.reader_page_url(item_url) if item_url else "",
                    "fileExt": file_ext,
                    "fileSize": file_size,
                    "durationSeconds": dur_sec,
                    "isMedia": kind in ("image", "video", "file", "sticker")
                    or (kind == "channels" and bool(thumb_url)),
                    "thumbUrl": thumb_url,
                    "mediaUrl": media_url,
                    "fileUrl": file_url,
                    "mediaLabel": media_label,
                }
                if ch_auth := convert_wechat_emojis(str(it.get("channels_author") or "").strip()):
                    entry["channelsAuthor"] = ch_auth
                if ch_desc := convert_wechat_emojis(str(it.get("channels_desc") or "").strip()):
                    entry["channelsDesc"] = ch_desc
                if link_is_oa is not None:
                    entry["isOa"] = link_is_oa
                    entry["sourceName"] = link_source_name
                    entry["sourceBrand"] = link_source_brand

                nested_raw = it.get("nested_items")
                is_nested = (
                    kind == "chat_history"
                    or (isinstance(nested_raw, list) and bool(nested_raw))
                    or bool(it.get("nested_title"))
                    or bool(it.get("nested_note"))
                )
                if is_nested:
                    n_children, n_date, _ = _serialize_list(
                        nested_raw if isinstance(nested_raw, list) else [],
                        prefix_id=item_id,
                    )
                    entry["nestedTitle"] = localize_chat_history_title(
                        convert_wechat_emojis(str(it.get("nested_title") or raw_title or "聊天记录").strip())
                    )
                    entry["nestedDateText"] = n_date
                    entry["nestedItems"] = n_children
                    if n_note := str(it.get("nested_note") or "").strip():
                        entry["nestedNote"] = n_note

                out.append(entry)
            return out, date_text, multi_day

        items_json, top_date, top_multi = _serialize_list(raw_items)
        self._remember_allowed(hid, allowed_avatars, allowed_item_media)
        reader_links = {u: self.reader_page_url(u) for u in dict.fromkeys(inline_urls) if u}
        reader_links = {k: v for k, v in reader_links.items() if v}

        return {
            "title": title,
            "dateText": top_date,
            "multiDay": top_multi,
            "items": items_json,
            "description": desc,
            "unavailable": not bool(items_json) and not bool(desc),
            "truncated": bool(ch.get("truncated")),
            "ticket": ticket,
            "readerLinks": reader_links,
        }

    async def handle_data(self, request: web.Request) -> web.Response:
        hid = request.match_info.get("hid", "")
        payload, err_resp = await read_json_payload(request)
        if err_resp is not None:
            return err_resp
        ticket_in = str(payload.get("ticket") or "")
        record, err = self._authorize(
            hid,
            init_data=str(payload.get("initData") or ""),
            ticket=ticket_in,
            sig=str(payload.get("sig") or ""),
        )
        if record is None:
            status = 404 if ("不存在" in err or "无效" in err) else 403
            return web.json_response({"error": err}, status=status, headers={"Cache-Control": "no-store"})
        ticket = self._stable_ticket(hid, ticket_in)
        data = await self._build_payload(record, ticket)
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def _fetch_external_image(self, url: str) -> tuple[bytes, str] | None:
        clean = _safe_http_url(url)
        if not clean:
            return None
        if self.core.link_http_client is not None:
            got = await stream_public_http(
                clean,
                http_client=self.core.link_http_client,
                max_bytes=6 * 1024 * 1024,
                timeout=10.0,
                abort_on_overflow=True,
            )
            if got is None:
                return None
            raw_b, ct, _, _ = got
            if raw_b:
                return raw_b, _sniff_image_mime(raw_b, ct)
            return None
        try:
            raw, ct, _ = await _fetch_public_bytes(
                clean,
                max_bytes=6 * 1024 * 1024,
                accept="image/*,*/*;q=0.5",
            )
            if raw:
                return raw, _sniff_image_mime(raw, ct)
        except Exception:
            return None
        return None

    async def _get_avatar_cached(self, key: str) -> tuple[bytes, str] | None:
        now = time.monotonic()
        hit = self._avatar_cache.get(key)
        if hit is not None and now < hit[2]:
            self._avatar_cache.move_to_end(key)
            return hit[0], hit[1]

        got: tuple[bytes, str] | None = None
        if key.startswith("u_"):
            ext_url = self._ext_avatar_urls.get(key, "")
            if ext_url:
                got = await self._fetch_external_image(ext_url)
        else:
            with contextlib.suppress(Exception):
                raw_wx = await self.core.wechat.avatar(key)
                if raw_wx:
                    got = (raw_wx, _sniff_image_mime(raw_wx))
            if got is None:
                fb_url = (
                    self._ext_avatar_urls.get(f"fb:{key}")
                    or str((self.core._contacts.get(key) or {}).get("avatar_url") or "")
                ).strip()
                if fb_url.startswith(("http://", "https://")):
                    got = await self._fetch_external_image(fb_url)
            if got is None:
                builtin_raw = await asyncio.to_thread(render_builtin_system_avatar, key)
                if builtin_raw:
                    got = (builtin_raw, "image/png")

        if got is None:
            return None
        raw_b, mime = got
        wxgf_av = _extract_wxgf_payload(raw_b, mime)
        if wxgf_av is not None:
            conv = await asyncio.to_thread(transcode_wxgf_to_png_or_gif, wxgf_av, ffmpeg_bin=self.core.ffmpeg_bin)
            if conv is None:
                return None
            raw_b, mime = conv
        self._store_avatar_cache(key, raw_b, mime, expires_at=now + 600.0)
        return raw_b, mime

    async def handle_avatar(self, request: web.Request) -> web.Response:
        hid = request.match_info.get("hid", "")
        key = request.match_info.get("key", "")
        ticket = request.query.get("ticket", "")
        tok = self.bot_token or "local-dev-token"
        if not verify_handoff_ticket(ticket, f"h:{hid}", tok, salt=self._sig_salt):
            return web.Response(status=403, text="forbidden")
        allowed = self._allowed.get(hid)
        if allowed is None or key not in allowed[0]:
            return web.Response(status=403, text="forbidden")
        got = await self._get_avatar_cached(key)
        if got is None:
            return web.Response(status=404, text="not found")
        return _cached_binary_response(request, got[0], got[1], cache_control="private, max-age=300")

    async def _ensure_allowed_loaded(
        self,
        hid: str,
        record: dict[str, Any],
        ticket: str,
    ) -> tuple[set[str], dict[str, dict[str, str]]] | None:
        allowed = self._allowed.get(hid)
        if allowed is not None:
            return allowed
        task = self._build_inflight.get(hid)
        if task is None:
            async def _run() -> tuple[dict[str, Any] | None, Exception | None]:
                try:
                    return await self._build_payload(record, ticket), None
                except Exception as exc:
                    return None, exc

            task = asyncio.create_task(_run())
            self._build_inflight[hid] = task

            def _on_done(
                t: asyncio.Task[tuple[dict[str, Any] | None, Exception | None]],
                key: str = hid,
            ) -> None:
                if self._build_inflight.get(key) is t:
                    self._build_inflight.pop(key, None)
                if not t.cancelled():
                    with contextlib.suppress(BaseException):
                        t.exception()

            task.add_done_callback(_on_done)
        _, err = await asyncio.shield(task)
        if err is not None:
            raise err
        return self._allowed.get(hid)

    async def _decode_web_visual_bytes(
        self,
        raw: bytes,
        *,
        kind: str,
        aes_key: str = "",
        preset_mime: str = "",
    ) -> tuple[bytes, str] | None:
        """Validate, AES-decrypt (`CBC(iv=key)` / `CBC(0)` / `ECB`), and transcode WXGF/WebM to `<img>`-safe bytes."""
        if not raw:
            return None

        payload = raw
        fmt = sniff_sticker_format(payload)
        if fmt is None and aes_key:
            dec = await asyncio.to_thread(decrypt_wechat_emoticon_aes, payload, aes_key)
            if dec is not None:
                payload = dec
                fmt = sniff_sticker_format(payload)

        wxgf_raw = _extract_wxgf_payload(payload, preset_mime if fmt in (None, "wxgf") else "")
        if fmt == "wxgf" or wxgf_raw is not None:
            target_wxgf = wxgf_raw if wxgf_raw is not None else payload
            return await asyncio.to_thread(
                transcode_wxgf_to_png_or_gif,
                target_wxgf,
                ffmpeg_bin=self.core.ffmpeg_bin,
            )

        if fmt == "webm":
            if kind == "sticker":
                with contextlib.suppress(MediaConversionError):
                    gif_b, _fn, _wk = await tg_sticker_to_png_or_gif(
                        payload,
                        "video/webm",
                        ffmpeg_bin=self.core.ffmpeg_bin,
                        cache=getattr(self.core, "sticker_cache", None),
                    )
                    if gif_b:
                        return gif_b, _sniff_image_mime(gif_b, "image/gif")
            return None

        if fmt is None:
            return None

        if kind == "sticker":
            info = await asyncio.to_thread(probe_sticker_image, payload)
            if info is None:
                return None
            return payload, _sniff_image_mime(payload, f"image/{info[0]}")

        return payload, _sniff_image_mime(payload, preset_mime)

    async def _recover_sticker_from_tg_source(self, from_svr_id: str) -> tuple[bytes, str] | None:
        """Recover plaintext sticker bytes from the originally bridged Telegram message mapped to `from_svr_id`."""
        find_fn = getattr(self.core.store, "find_tg_msgs_by_wx_server", None)
        if not callable(find_fn):
            return None
        hits = find_fn(from_svr_id)
        if not hits:
            return None

        user_client = getattr(self.core, "user", None) if getattr(self.core, "user_ready", False) else None
        bot_client = getattr(self.core, "bot", None)
        sticker_cache = getattr(self.core, "sticker_cache", None)

        for tg_chat, side, tg_msg_id in hits[:4]:
            clients = (
                [c for c in (user_client, bot_client) if c is not None]
                if side == "user"
                else [c for c in (bot_client, user_client) if c is not None]
            )
            for client in clients:
                if not callable(getattr(client, "get_messages", None)) or not callable(
                    getattr(client, "download_media", None)
                ):
                    continue
                msg = None
                with contextlib.suppress(Exception):
                    msg = await client.get_messages(tg_chat, ids=tg_msg_id)
                if msg is None or (getattr(msg, "media", None) is None and getattr(msg, "sticker", None) is None):
                    continue
                raw_tg: bytes | None = None
                with contextlib.suppress(Exception):
                    dl = await client.download_media(msg, file=bytes)
                    if isinstance(dl, (bytes, bytearray)) and dl:
                        raw_tg = bytes(dl)
                if not raw_tg:
                    continue
                mime_hint = str(
                    getattr(getattr(msg, "file", None), "mime_type", "")
                    or getattr(getattr(msg, "document", None), "mime_type", "")
                    or ""
                ).strip()
                decoded = await self._decode_web_visual_bytes(raw_tg, kind="sticker", preset_mime=mime_hint)
                if decoded is not None:
                    return decoded
                with contextlib.suppress(MediaConversionError, Exception):
                    conv_b, _fn, _wk = await tg_sticker_to_png_or_gif(
                        raw_tg,
                        mime_hint or "image/webp",
                        ffmpeg_bin=self.core.ffmpeg_bin,
                        cache=sticker_cache,
                    )
                    if conv_b:
                        return conv_b, _sniff_image_mime(conv_b, "image/gif")
        return None

    async def handle_item_media(self, request: web.Request) -> web.StreamResponse:
        hid = request.match_info.get("hid", "")
        item_id = request.match_info.get("item_id", "")
        if not _HID_RE.fullmatch(hid) or not _ITEM_ID_RE.fullmatch(item_id):
            return web.json_response({"error": "无效的附件请求"}, status=404, headers={"Cache-Control": "no-store"})
        ticket = request.query.get("ticket", "")
        tok = self.bot_token or "local-dev-token"
        if not verify_handoff_ticket(ticket, f"h:{hid}", tok, salt=self._sig_salt):
            return web.json_response({"error": "凭证无效或已过期"}, status=403, headers={"Cache-Control": "no-store"})

        record = self.core.store.get_history_record(hid)
        if record is None:
            return web.json_response({"error": "聊天记录不存在"}, status=404, headers={"Cache-Control": "no-store"})

        allowed = await self._ensure_allowed_loaded(hid, record, ticket)
        meta = allowed[1].get(item_id) if allowed is not None else None
        if meta is None:
            return web.json_response({"error": "无权访问该附件"}, status=403, headers={"Cache-Control": "no-store"})

        kind = meta["kind"]
        wx_msg = meta.get("wx_msg", "")
        title = meta.get("title", "")
        ext_url = meta.get("ext_url", "")
        want_thumb = request.query.get("variant") == "thumb"
        as_download = request.query.get("dl") == "1"

        if want_thumb and kind not in ("image", "video", "channels", "link"):
            return web.json_response({"error": "该附件无缩略图"}, status=404, headers={"Cache-Control": "no-store"})

        # Buffered + WXGF-transcoding path for images, stickers, and thumbnails
        if want_thumb or kind in ("image", "sticker", "channels", "link"):
            tier = "thumb" if want_thumb else "full"
            cache_key = (wx_msg or hid, item_id, tier)
            now = time.monotonic()
            cached = self._media_cache.get(cache_key)
            if cached is not None and now < cached[2]:
                self._media_cache.move_to_end(cache_key)
                return _cached_binary_response(request, cached[0], cached[1], cache_control="private, max-age=300")

            decoded: tuple[bytes, str] | None = None
            aes_key = meta.get("aes_key", "")
            st_md5 = meta.get("md5", "")
            st_svr = meta.get("from_svr_id", "")
            sticker_cache = getattr(self.core, "sticker_cache", None)

            from_sticker_disk_cache = False
            if kind == "sticker" and st_md5 and sticker_cache is not None:
                get_md5 = getattr(sticker_cache, "get_by_wechat_md5", None)
                if callable(get_md5):
                    cached_stk = await asyncio.to_thread(get_md5, st_md5)
                    if cached_stk:
                        decoded = await self._decode_web_visual_bytes(
                            cached_stk,
                            kind="sticker",
                            preset_mime="image/gif",
                        )
                        if decoded is not None:
                            from_sticker_disk_cache = True

            should_try_local = bool(wx_msg) and (kind != "link" or bool(meta.get("has_local_thumb")))
            if decoded is None and should_try_local:
                local_raw: bytes | None = None
                local_mime = "image/jpeg"
                try:
                    local_raw, local_mime = await self.core.wechat.history_item_media(wx_msg, item_id, tier=tier)
                except WeChatdError:
                    if want_thumb and kind == "image":
                        with contextlib.suppress(WeChatdError):
                            local_raw, local_mime = await self.core.wechat.history_item_media(
                                wx_msg, item_id, tier="full"
                            )
                if local_raw:
                    decoded = await self._decode_web_visual_bytes(
                        local_raw,
                        kind=kind,
                        aes_key=aes_key,
                        preset_mime=local_mime,
                    )

            seen_cdn: set[str] = set()
            if decoded is None:
                cdn_candidates: list[tuple[str, str]] = []
                if kind == "sticker":
                    for u in (meta.get("cdn_urls") or "").splitlines():
                        cu = u.strip()
                        if cu:
                            cdn_candidates.append((cu, aes_key))
                    if ext_url:
                        cdn_candidates.append((ext_url, aes_key))
                elif kind == "image":
                    c_thumb_u = meta.get("cdn_thumb_url", "")
                    c_thumb_k = meta.get("cdn_thumb_key", "")
                    c_data_u = meta.get("cdn_data_url", "")
                    c_data_k = meta.get("cdn_data_key", "")
                    if want_thumb:
                        cdn_candidates.extend([(c_thumb_u, c_thumb_k), (c_data_u, c_data_k)])
                    else:
                        cdn_candidates.extend([(c_data_u, c_data_k), (c_thumb_u, c_thumb_k)])
                elif kind == "link":
                    if ext_url:
                        cdn_candidates.append((ext_url, ""))
                    c_thumb_u = meta.get("cdn_thumb_url", "")
                    c_thumb_k = meta.get("cdn_thumb_key", "")
                    if c_thumb_u:
                        cdn_candidates.append((c_thumb_u, c_thumb_k))
                elif ext_url:
                    cdn_candidates.append((ext_url, ""))

                for cand_url, cand_key in cdn_candidates:
                    cu = (cand_url or "").strip()
                    if not cu.startswith(("http://", "https://")) or cu in seen_cdn:
                        continue
                    seen_cdn.add(cu)
                    ext_hit = await self._fetch_external_image(cu)
                    if ext_hit is None:
                        continue
                    decoded = await self._decode_web_visual_bytes(
                        ext_hit[0],
                        kind=kind,
                        aes_key=cand_key,
                        preset_mime=ext_hit[1],
                    )
                    if decoded is not None:
                        break

            # Retroactive Telegram source lookup for self-sent / custom stickers whose local WeChat
            # `cache/YYYY-MM/Emoticon/<md5>` file is AES-encrypted without a WCDB/emoticon.db `aes_key`.
            if decoded is None and kind == "sticker" and st_svr:
                decoded = await self._recover_sticker_from_tg_source(st_svr)

            if decoded is None:
                log.warning(
                    "History item media unavailable: hid=%s item=%s kind=%s tier=%s wx_msg=%s cdn_candidates=%d has_aes=%s",
                    hid,
                    item_id,
                    kind,
                    tier,
                    wx_msg or "-",
                    len(seen_cdn),
                    bool(aes_key),
                )
                return web.json_response(
                    {"error": "该附件未在桌面端微信缓存"},
                    status=404,
                    headers={"Cache-Control": "no-store"},
                )

            raw, mime = decoded
            if kind == "sticker" and st_md5 and sticker_cache is not None and not from_sticker_disk_cache:
                put_md5 = getattr(sticker_cache, "put_by_wechat_md5", None)
                if callable(put_md5):
                    await asyncio.to_thread(put_md5, st_md5, raw)

            if len(raw) <= 4 * 1024 * 1024:
                if prev := self._media_cache.pop(cache_key, None):
                    self._media_cache_bytes = max(0, self._media_cache_bytes - len(prev[0]))
                self._media_cache[cache_key] = (raw, mime, now + 900.0)
                self._media_cache_bytes += len(raw)
                while len(self._media_cache) > 96 or self._media_cache_bytes > 16 * 1024 * 1024:
                    _, ev = self._media_cache.popitem(last=False)
                    self._media_cache_bytes = max(0, self._media_cache_bytes - len(ev[0]))

            return _cached_binary_response(request, raw, mime, cache_control="private, max-age=300")

        # Streaming HTTP Range passthrough for full videos and downloadable files
        if not wx_msg:
            return web.json_response({"error": "该附件未在桌面端微信缓存"}, status=404, headers={"Cache-Control": "no-store"})

        is_head = request.method == "HEAD"
        range_hdr = (request.headers.get("Range") or "").strip() or None
        if_range_hdr = (request.headers.get("If-Range") or "").strip() or None
        inm_hdr = None if range_hdr else ((request.headers.get("If-None-Match") or "").strip() or None)
        default_mime = "video/mp4" if kind == "video" else "application/octet-stream"

        try:
            async with self.core.wechat.open_history_item_media_stream(
                wx_msg,
                item_id,
                tier="full",
                range_header=range_hdr,
                if_range=if_range_hdr,
                if_none_match=inm_hdr,
                method="HEAD" if is_head else "GET",
            ) as upstream:
                if upstream.status_code >= 400 and upstream.status_code != 416:
                    await upstream.aread()
                    return web.json_response(
                        {"error": "该附件未在桌面端微信缓存"},
                        status=404 if upstream.status_code == 404 else upstream.status_code,
                        headers={"Cache-Control": "no-store"},
                    )

                headers_out: dict[str, str] = {
                    "Cache-Control": "private, max-age=300",
                    "Accept-Ranges": "bytes",
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                }
                up_ct = (upstream.headers.get("content-type") or "").split(";", 1)[0].strip()
                headers_out["Content-Type"] = up_ct or default_mime
                for h_name in ("Content-Range", "Content-Length", "ETag"):
                    if h_val := upstream.headers.get(h_name):
                        headers_out[h_name] = h_val
                if as_download:
                    headers_out["Content-Disposition"] = _content_disposition_attachment(title or f"file-{item_id}")

                if upstream.status_code in (304, 416) or is_head:
                    return web.Response(status=upstream.status_code, headers=headers_out)

                stream_resp = web.StreamResponse(status=upstream.status_code, headers=headers_out)
                await stream_resp.prepare(request)
                with contextlib.suppress(ConnectionResetError, asyncio.CancelledError):
                    async for chunk in upstream.aiter_bytes(chunk_size=64 * 1024):
                        if chunk:
                            await stream_resp.write(chunk)
                    await stream_resp.write_eof()
                return stream_resp
        except (WeChatdError, httpx.HTTPError, OSError):
            return web.json_response(
                {"error": "读取聊天记录附件失败"},
                status=404,
                headers={"Cache-Control": "no-store"},
            )
