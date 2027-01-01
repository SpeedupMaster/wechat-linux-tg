"""Contact Profile Mini App web controller (`/contact/{eid}*`)."""
from __future__ import annotations

import contextlib
import hashlib
import html as _html
import logging
import re
import secrets
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from aiohttp import web

from ..emojis import convert_wechat_emojis
from ..regions import format_region_zh, localize_region_text
from ..web import load_bytes
from .auth import (
    CONTACT_PREFIX,
    make_contact_sig,
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    should_sign_inapp_nav,
    verify_contact_sig,
    verify_handoff_ticket,
    verify_init_data,
)

if TYPE_CHECKING:
    from ..core import BridgeCore

log = logging.getLogger(__name__)

_CONTACT_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_CONTACT_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,54}$")
_CHINA_TZ = timezone(timedelta(hours=8))

_AVATAR_CACHE_MAX_ITEMS = 200
_AVATAR_CACHE_MAX_BYTES = 4 * 1024 * 1024
_AVATAR_CACHE_TTL = 1800.0
_AVATAR_MISSING_TTL = 120.0

_SYSTEM_IDS = frozenset({
    "filehelper",
    "fmessage",
    "medianote",
    "floatbottle",
    "qmessage",
    "tmessage",
    "newsapp",
    "weibo",
    "qqmail",
    "weixin",
    "@placeholder_foldgroup",
})

_RELATION_LABELS = {
    "friend": "微信好友",
    "non_contact": "非好友",
    "unknown": "好友关系未知",
}

CONTACT_SOURCE_CODE_LABELS: dict[int, str] = {
    1: "通过 QQ 号添加",
    3: "通过搜索微信号添加",
    6: "通过好友验证添加",
    10: "通过手机通讯录添加",
    13: "通过手机通讯录添加",
    14: "通过群聊添加",
    15: "通过搜索手机号添加",
    17: "通过名片分享添加",
    18: "通过附近的人添加",
    30: "通过扫一扫添加",
    31: "通过 Facebook 添加",
}


def is_group_id(wx_id: str) -> bool:
    s = (wx_id or "").strip()
    return s.endswith(("@chatroom", "@im.chatroom"))


def is_openim_id(wx_id: str) -> bool:
    return (wx_id or "").strip().endswith("@openim")


def format_contact_region_zh(contact: dict[str, Any] | None) -> str:
    """Format `region_parts` or legacy `region` into a localized Simplified Chinese label."""
    if not isinstance(contact, dict):
        return ""
    rp = contact.get("region_parts")
    if isinstance(rp, dict):
        formatted = format_region_zh(rp, sep=" ", omit_cn=True)
        if formatted:
            return formatted
    raw_reg = str(contact.get("region") or "").strip()
    if raw_reg:
        return localize_region_text(raw_reg, sep=" ")
    return ""


def format_contact_source_zh(contact: dict[str, Any] | None) -> str:
    if not isinstance(contact, dict):
        return ""
    code = contact.get("source_code")
    if isinstance(code, int) and not isinstance(code, bool):
        return CONTACT_SOURCE_CODE_LABELS.get(code, "")
    return ""


def format_contact_added_at_zh(contact: dict[str, Any] | None) -> str:
    if not isinstance(contact, dict):
        return ""
    ts = contact.get("added_at")
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        return ""
    try:
        dt = datetime.fromtimestamp(ts, tz=_CHINA_TZ)
        return dt.strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def sniff_image_mime(raw: bytes) -> str:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


class ContactsWebController:
    """Single-contact profile Mini App controller served on `ReaderServer`."""

    def __init__(
        self,
        core: BridgeCore,
        *,
        public_url: str = "",
        web_app_name: str = "",
    ) -> None:
        self.core = core
        self.public_url = (public_url or "").strip().rstrip("/")
        self.web_app_name = (web_app_name or "").strip().strip("/")
        try:
            parsed = urlsplit(self.public_url)
            self.prefix = parsed.path.rstrip("/") if parsed.scheme else ""
        except ValueError:
            self.prefix = ""

        self._entries: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._avatar_cache: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._avatar_cache_bytes: int = 0
        self._avatar_missing: OrderedDict[str, float] = OrderedDict()

    @property
    def _bot_token(self) -> str:
        return str(getattr(self.core.config, "tg_bot_token", "") or "")

    def _cached_bot_username(self, explicit: str = "") -> str:
        cand = (explicit or getattr(self.core, "_bot_username_cache", "") or "").strip().lstrip("@")
        return cand

    def make_entry_id(self, wx_id: str, *, tab: str = "") -> str:
        uid = str(wx_id or "").strip()
        tab_norm = "labels" if tab == "labels" else ""
        if uid and _CONTACT_ID_SAFE_RE.fullmatch(uid):
            return f"l_{uid}" if tab_norm == "labels" else f"u_{uid}"
        for existing_eid, (ex_uid, ex_tab) in self._entries.items():
            if ex_uid == uid and ex_tab == tab_norm:
                self._entries.move_to_end(existing_eid)
                return existing_eid
        eid = f"x_{secrets.token_hex(8)}"
        while len(self._entries) >= 500:
            self._entries.popitem(last=False)
        self._entries[eid] = (uid, tab_norm)
        return eid

    def resolve_entry(self, eid: str) -> tuple[str, str] | None:
        if not eid or not _CONTACT_ENTRY_RE.fullmatch(eid):
            return None
        if eid.startswith("u_") and _CONTACT_ID_SAFE_RE.fullmatch(eid[2:]):
            uid = eid[2:]
            return None if is_group_id(uid) else (uid, "")
        if eid.startswith("l_") and _CONTACT_ID_SAFE_RE.fullmatch(eid[2:]):
            uid = eid[2:]
            return None if is_group_id(uid) else (uid, "labels")
        if eid in self._entries:
            self._entries.move_to_end(eid)
            uid, tab = self._entries[eid]
            return None if (not uid or is_group_id(uid)) else (uid, tab)
        return None

    def contact_link(
        self,
        wx_id: str,
        *,
        tab: str = "",
        bot_username: str = "",
        signed: bool = False,
    ) -> str:
        eid = self.make_entry_id(wx_id, tab=tab)
        bot_clean = self._cached_bot_username(bot_username)
        if not signed and self.web_app_name and bot_clean:
            return f"https://t.me/{bot_clean}/{quote(self.web_app_name)}?startapp={CONTACT_PREFIX}{eid}"
        sig = make_contact_sig(eid, self._bot_token)
        return f"{self.public_url}/contact/{quote(eid)}?sig={sig}"

    def embedded_page_url(self, wx_id: str, *, signed: bool = False) -> str:
        eid = self.make_entry_id(wx_id)
        qs = "embedded=1&back=1"
        if signed:
            sig = make_contact_sig(eid, self._bot_token)
            qs += f"&sig={quote(sig, safe='')}"
        return f"{self.prefix}/contact/{quote(eid)}?{qs}"

    def render_shell(self, eid: str, *, sig: str = "", embedded: bool = False) -> web.Response:
        resolved = self.resolve_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_tab = resolved[1] if resolved is not None else ""
        raw_html = load_bytes("contact.html")
        return render_miniapp_shell(
            raw_html,
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialTab": init_tab,
                "embedded": embedded,
            },
            allow_media=False,
        )

    def register_routes(self, app: web.Application) -> None:
        prefixes = [""]
        if self.prefix:
            prefixes.append(self.prefix)
        for pfx in prefixes:
            app.router.add_get(f"{pfx}/contact/{{eid}}", self._handle_page)
            app.router.add_post(f"{pfx}/contact/{{eid}}/data", self._handle_data)
            app.router.add_get(f"{pfx}/contact/{{eid}}/avatar/{{wx_id}}", self._handle_avatar)

    def prune_expired_caches(self, *, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else float(now)
        removed = 0
        for k, (raw, _mime, cached_at) in list(self._avatar_cache.items()):
            if (ts - cached_at) >= _AVATAR_CACHE_TTL:
                self._avatar_cache.pop(k, None)
                self._avatar_cache_bytes = max(0, self._avatar_cache_bytes - len(raw))
                removed += 1
        for k, missed_at in list(self._avatar_missing.items()):
            if (ts - missed_at) >= _AVATAR_MISSING_TTL:
                self._avatar_missing.pop(k, None)
                removed += 1
        return removed

    async def close(self) -> None:
        self._avatar_cache.clear()
        self._avatar_cache_bytes = 0
        self._avatar_missing.clear()

    def _authorize(
        self,
        eid: str,
        *,
        init_data: str = "",
        ticket: str = "",
        sig: str = "",
    ) -> str:
        if self.resolve_entry(eid) is None:
            return "好友资料链接无效或已过期"
        bot_token = self._bot_token
        owner = self.core.store.owner
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not owner or int(uid) != int(owner):
                    return "只有桥接账号本人可以查看好友资料"
                return ""
            if not (ticket and verify_handoff_ticket(ticket, f"c:{eid}", bot_token)) and not (
                sig and verify_contact_sig(sig, eid, bot_token)
            ):
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"c:{eid}", bot_token):
            return ""
        if sig and verify_contact_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开好友资料"

    async def _handle_page(self, request: web.Request) -> web.Response:
        return self.render_shell(
            request.match_info["eid"],
            sig=request.query.get("sig", ""),
            embedded=request.query.get("embedded") == "1",
        )

    def _build_moments_urls(self, wx_id: str, *, signed: bool = False) -> tuple[str, str]:
        reader = getattr(self.core, "reader", None)
        if reader is None or not getattr(reader, "enabled", False) or getattr(reader, "moments", None) is None:
            return "", ""
        bot_uname = self._cached_bot_username()
        url = reader.build_moments_url(author=wx_id, bot_username=bot_uname, signed=signed) or ""
        if not url:
            return "", ""
        if "?startapp=" in url:
            start_param = url.split("?startapp=", 1)[1]
            return url, f"{self.prefix}/?tgWebAppStartParam={start_param}&back=1"
        if self.public_url and url.startswith(self.public_url):
            rel = url[len(self.public_url) :]
            sep = "&" if "?" in rel else "?"
            return url, f"{self.prefix}{rel}{sep}back=1"
        return url, ""

    async def _load_contact_and_labels(
        self,
        wx_id: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        if force_refresh or wx_id not in self.core._contacts:
            with contextlib.suppress(Exception):
                await self.core.refresh_contacts()
        contact = self.core._contacts.get(wx_id)
        all_labels: list[dict[str, Any]] = []
        fetch_labels = getattr(self.core.wechat, "contact_labels", None)
        if callable(fetch_labels):
            with contextlib.suppress(Exception):
                raw_labels = await fetch_labels()
                for lb in raw_labels or ():
                    if isinstance(lb, dict) and lb.get("id") is not None and lb.get("name"):
                        all_labels.append(
                            {
                                "id": int(lb["id"]),
                                "name": str(lb["name"]),
                                "sortOrder": int(lb.get("sort_order") or lb.get("sortOrder") or 0),
                            }
                        )
        return (dict(contact) if isinstance(contact, dict) else None), all_labels

    def _build_contact_state(
        self,
        wx_id: str,
        eid: str,
        ticket: str,
        contact: dict[str, Any] | None,
        all_labels: list[dict[str, Any]],
        *,
        signed: bool = False,
    ) -> dict[str, Any]:
        c = contact or {"wxid": wx_id}
        nickname = str(c.get("nickname") or "").strip()
        remark = str(c.get("remark") or "").strip()
        alias = str(c.get("alias") or "").strip()
        description = str(c.get("description") or "").strip()
        display_name = remark or nickname or alias or wx_id

        relation = str(c.get("relation") or ("friend" if contact is not None else "unknown"))
        is_wecom = bool(c.get("is_wecom")) or is_openim_id(wx_id)
        is_oa = bool(c.get("is_official_account")) or wx_id.startswith("gh_")
        self_wxid = str(self.core.store.get("self_wxid") or "").strip()
        is_self = bool(self_wxid and wx_id == self_wxid)

        region = format_contact_region_zh(c)
        signature = convert_wechat_emojis(str(c.get("signature") or "").strip())
        gender = str(c.get("gender") or "").strip()
        if gender not in ("male", "female"):
            gender = ""
        source_label = format_contact_source_zh(c)
        added_at = format_contact_added_at_zh(c)

        wecom_info: dict[str, Any] | None = None
        raw_wecom = c.get("wecom_info")
        if isinstance(raw_wecom, dict):
            comp = str(raw_wecom.get("company") or c.get("organization") or "").strip()
            cinfo = list(raw_wecom.get("customInfo") or [])
            ch_u = str(raw_wecom.get("channelsUsername") or "").strip()
            if comp or cinfo or ch_u:
                wecom_info = {"company": comp, "customInfo": cinfo, "channelsUsername": ch_u}
        elif c.get("organization"):
            wecom_info = {"company": str(c["organization"]).strip(), "customInfo": [], "channelsUsername": ""}

        raw_labels = c.get("labels")
        shown_labels = [
            {"id": int(lb["id"]), "name": str(lb.get("name") or "")}
            for lb in (raw_labels if isinstance(raw_labels, list) else [])
            if isinstance(lb, dict) and lb.get("id") is not None and lb.get("name")
        ]

        privacy_out: dict[str, bool] | None = None
        if relation != "non_contact" and not is_oa and not is_wecom:
            raw_priv = c.get("privacy")
            if isinstance(raw_priv, dict):
                privacy_out = {
                    "chatsOnly": bool(raw_priv.get("chatsOnly")),
                    "hideMyPosts": bool(raw_priv.get("hideMyPosts")),
                    "hideTheirPosts": bool(raw_priv.get("hideTheirPosts")),
                }

        moments_url = ""
        moments_page_url = ""
        if relation != "non_contact" and not is_oa and wx_id not in _SYSTEM_IDS:
            moments_url, moments_page_url = self._build_moments_urls(wx_id, signed=signed)

        can_message = bool(relation != "non_contact" and not is_self)
        relay_enabled = bool(getattr(self.core, "relay_enabled", True))
        relay_ready = bool(getattr(self.core, "relay_ready", False))
        call_eligible = bool(
            relation != "non_contact"
            and not is_self
            and not is_oa
            and wx_id not in _SYSTEM_IDS
        )
        can_call = bool(call_eligible and relay_enabled and relay_ready)
        call_disabled = bool(call_eligible and not can_call)
        call_disabled_reason = (
            ""
            if can_call
            else ("未开启音视频通话" if not relay_enabled else "未登录辅助通话号")
            if call_disabled
            else ""
        )
        can_video_call = bool(can_call)

        avatar_url = f"{self.prefix}/contact/{quote(eid)}/avatar/{quote(wx_id, safe='')}?ticket={quote(ticket, safe='')}"

        return {
            "contact": {
                "id": wx_id,
                "isWecom": is_wecom,
                "displayName": display_name,
                "displayNameRendered": convert_wechat_emojis(display_name),
                "nickname": nickname,
                "nicknameRendered": convert_wechat_emojis(nickname),
                "remark": remark,
                "description": description,
                "remarkImageRevision": "",
                "remarkImageUrl": "",
                "remarkPending": False,
                "alias": alias,
                "region": region,
                "signature": signature,
                "gender": gender,
                "source": source_label,
                "addedAt": added_at,
                "wecomInfo": wecom_info,
                "relation": relation,
                "relationLabel": _RELATION_LABELS.get(relation, relation),
                "avatarUrl": avatar_url,
                "muted": bool(c.get("is_muted")),
                "pinned": bool(c.get("is_pinned")),
                "folded": bool(c.get("is_folded")),
                "foldSyncing": False,
                "canFold": False,
                "starred": bool(c.get("is_starred")),
                "blocked": bool(c.get("is_blocked")),
                "marksSyncing": False,
                "canStar": False,
                "canBlock": False,
                "canEditChatSettings": False,
                "canEditPrivacy": False,
                "canMessage": can_message,
                "canCall": can_call,
                "showCallButton": call_eligible,
                "callDisabled": call_disabled,
                "callDisabledReason": call_disabled_reason,
                "canVideoCall": can_video_call,
                "nativeVoipCall": relay_ready,
                "canAddFriend": False,
                "privacy": privacy_out,
                "privacyVersion": "",
                "privacyUnavailable": "",
                "canEditRemark": False,
                "canEditDescription": False,
                "canEditRemarkImage": False,
                "canEditLabels": False,
                "canRemove": False,
                "labels": shown_labels,
                "labelsSyncing": False,
                "momentsUrl": moments_url,
                "momentsPageUrl": moments_page_url,
                "autoRename": False,
            },
            "allLabels": all_labels,
            "labelsRefreshPending": False,
            "labelsError": "",
        }

    async def _handle_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        payload, err_resp = await read_json_payload(request)
        if err_resp is not None:
            return err_resp

        init_data = str(payload.get("initData") or "")
        ticket_in = str(payload.get("ticket") or "")
        sig_in = str(payload.get("sig") or "")
        err = self._authorize(eid, init_data=init_data, ticket=ticket_in, sig=sig_in)
        if err:
            return web.json_response(
                {"error": err},
                status=404 if ("无效" in err or "过期" in err) else 403,
                headers={"Cache-Control": "no-store"},
            )

        resolved = self.resolve_entry(eid)
        assert resolved is not None
        wx_id, _ = resolved
        ticket = make_stable_handoff_ticket(f"c:{eid}", self._bot_token, ticket_in)
        use_signed = should_sign_inapp_nav(init_data, sig_in, self._bot_token)
        action = str(payload.get("action") or "get").strip()

        if action == "get":
            force = bool(payload.get("refresh"))
            contact, all_labels = await self._load_contact_and_labels(wx_id, force_refresh=force)
            state = self._build_contact_state(wx_id, eid, ticket, contact, all_labels, signed=use_signed)
            res: dict[str, Any] = {"ticket": ticket, **state}
            if force:
                res["notice"] = "已刷新本地微信资料"
            return web.json_response(res, headers={"Cache-Control": "no-store"})

        if action == "open_chat":
            contact = self.core._contacts.get(wx_id) or {}
            is_oa = bool(contact.get("is_official_account")) or wx_id.startswith("gh_")
            fallback_name = str(payload.get("name") or "").strip() or self.core.contact_display_name(wx_id, fallback=wx_id)
            try:
                tg_chat, tg_topic = await self.core.resolve_target(
                    wx_id,
                    is_group=False,
                    is_official_account=is_oa,
                    fallback_name=fallback_name,
                )
            except Exception as exc:
                return web.json_response(
                    {"error": f"打开 Telegram 会话失败：{exc}"},
                    status=500,
                    headers={"Cache-Control": "no-store"},
                )
            from ..formatting import format_telegram_jump_url

            chat_url = format_telegram_jump_url(tg_chat, tg_topic) or ""
            msg = "正在打开 Telegram 会话…" if chat_url else "已创建 Telegram 会话，请在聊天列表中打开"
            return web.json_response(
                {"ticket": ticket, "ok": True, "chatUrl": chat_url, "message": msg},
                headers={"Cache-Control": "no-store"},
            )

        if action == "start_call":
            call_type = "video" if str(payload.get("callType") or "voice").strip().lower() == "video" else "voice"
            owner = int(self.core.store.owner or 0)
            peer_name = str(payload.get("name") or "").strip() or self.core.contact_display_name(wx_id, fallback=wx_id)
            calls_mgr = getattr(self.core, "calls", None)
            if calls_mgr is None:
                return web.json_response(
                    {"error": "当前实例未启用音视频通话模块"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            call_res = await calls_mgr.start_outbound_call(
                thread_id=wx_id,
                peer_name=peer_name,
                media=call_type,
                notify_chat_id=owner,
            )
            if not call_res.get("ok"):
                err_txt = _html.unescape(re.sub(r"<[^>]+>", "", str(call_res.get("message") or "发起通话失败"))).strip()
                return web.json_response(
                    {"error": err_txt},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            return web.json_response(
                {
                    "ticket": ticket,
                    "ok": True,
                    "nativeVoip": True,
                    "message": "正在呼叫你的 Telegram，请接听原生电话",
                },
                headers={"Cache-Control": "no-store"},
            )

        return web.json_response(
            {"error": "当前 Linux 微信零注入模式暂不支持该修改操作"},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    async def get_avatar_bytes(self, wx_id: str) -> tuple[bytes, str] | None:
        uid = (wx_id or "").strip()
        if not uid:
            return None
        now = time.monotonic()
        hit = self._avatar_cache.get(uid)
        if hit is not None:
            raw, mime, ts = hit
            if (now - ts) < _AVATAR_CACHE_TTL:
                self._avatar_cache.move_to_end(uid)
                return raw, mime
            self._avatar_cache.pop(uid, None)
            self._avatar_cache_bytes = max(0, self._avatar_cache_bytes - len(raw))

        missed_at = self._avatar_missing.get(uid)
        if missed_at is not None and (now - missed_at) < _AVATAR_MISSING_TTL:
            return None

        raw_bytes: bytes | None = None
        with contextlib.suppress(Exception):
            raw_bytes = await self.core.wechat.avatar(uid)
        if not raw_bytes:
            self._avatar_missing[uid] = now
            self._avatar_missing.move_to_end(uid)
            while len(self._avatar_missing) > 512:
                self._avatar_missing.popitem(last=False)
            return None

        mime = sniff_image_mime(raw_bytes)
        if len(raw_bytes) <= _AVATAR_CACHE_MAX_BYTES // 2:
            prev = self._avatar_cache.pop(uid, None)
            if prev is not None:
                self._avatar_cache_bytes = max(0, self._avatar_cache_bytes - len(prev[0]))
            self._avatar_cache[uid] = (raw_bytes, mime, now)
            self._avatar_cache_bytes += len(raw_bytes)
            while (
                len(self._avatar_cache) > _AVATAR_CACHE_MAX_ITEMS
                or self._avatar_cache_bytes > _AVATAR_CACHE_MAX_BYTES
            ):
                _, (ev_raw, _, _) = self._avatar_cache.popitem(last=False)
                self._avatar_cache_bytes = max(0, self._avatar_cache_bytes - len(ev_raw))
        self._avatar_missing.pop(uid, None)
        return raw_bytes, mime

    async def _handle_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        wx_id = request.match_info["wx_id"]
        ticket = request.query.get("ticket", "")
        resolved = self.resolve_entry(eid)
        if resolved is None or resolved[0] != wx_id:
            return web.Response(status=404)
        if not verify_handoff_ticket(ticket, f"c:{eid}", self._bot_token):
            return web.Response(status=403)
        res = await self.get_avatar_bytes(wx_id)
        if res is None:
            return web.Response(status=404)
        raw, mime = res
        etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers={"ETag": etag, "Cache-Control": "private, max-age=1800"})
        return web.Response(
            body=raw,
            content_type=mime,
            headers={"ETag": etag, "Cache-Control": "private, max-age=1800"},
        )
