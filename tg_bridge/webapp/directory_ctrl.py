"""WeChat Address Book (通讯录) Mini App web controller (`/directory/{eid}*`)."""
from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from aiohttp import web

from ..emojis import convert_wechat_emojis
from ..pinyin import char_pinyin_initial, pinyin_initials
from ..web import load_bytes
from .auth import (
    DIRECTORY_PREFIX,
    make_directory_sig,
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    should_sign_inapp_nav,
    verify_directory_sig,
    verify_handoff_ticket,
    verify_init_data,
)
from .contacts_ctrl import ContactsWebController, is_group_id, is_openim_id

if TYPE_CHECKING:
    from ..core import BridgeCore

log = logging.getLogger(__name__)

_DIR_TABS = frozenset({
    "main",
    "requests",
    "chats_only",
    "groups",
    "new_group",
    "labels",
    "oa",
    "wecom",
    "blocked",
    "add",
})

_DIR_SYSTEM_IDS = frozenset({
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

_ALPHA_RE = re.compile(r"[A-Za-z]")

_ZERO_INJECT_CAPABILITIES: dict[str, bool] = {
    "addFriend": False,
    "createGroup": False,
    "editLabels": False,
    "deleteRequest": False,
    "acceptChatsOnly": False,
    "oaMenu": False,
    "oaDiscover": False,
    "oaFeed": False,
    "oaManage": False,
    "groupDetail": False,
    "syncContacts": True,
}


def _pinyin_letter(text: str, *, py_hint: str = "") -> str:
    hint = (py_hint or "").strip()
    if hint and _ALPHA_RE.match(hint[0]):
        return hint[0].upper()
    s = (text or "").strip()
    if not s:
        return "#"
    ch = char_pinyin_initial(s[0])
    return ch if ("A" <= ch <= "Z") else "#"


def _pinyin_sort_key(text: str, *, py_hint: str = "") -> tuple[int, str, str]:
    letter = _pinyin_letter(text, py_hint=py_hint)
    rank = (ord(letter) - ord("A")) if ("A" <= letter <= "Z") else 26
    hint = (py_hint or "").strip().lower()
    if hint:
        return (rank, hint, (text or "").lower())
    init = pinyin_initials(text)
    return (rank, init or (text or "").lower(), (text or "").lower())


def _extract_py_hint(c: dict[str, Any]) -> str:
    for key in ("quan_pin", "pinyin_initial"):
        val = str(c.get(key) or "").strip()
        if val and _ALPHA_RE.match(val[0]):
            return val
    return ""


def _rel_time_zh(ts: Any) -> str:
    try:
        t = int(ts)
    except (TypeError, ValueError):
        return ""
    if t <= 0:
        return ""
    secs = max(0, int(time.time()) - t)
    if secs < 60:
        return "刚刚"
    if secs < 3600:
        return f"{secs // 60} 分钟前"
    if secs < 86400:
        return f"{secs // 3600} 小时前"
    if secs < 30 * 86400:
        return f"{secs // 86400} 天前"
    return time.strftime("%Y-%m-%d", time.localtime(t))


class DirectoryWebController:
    """WeChat Address Book (通讯录) Mini App controller served on `ReaderServer`."""

    def __init__(
        self,
        core: BridgeCore,
        contacts_ctrl: ContactsWebController,
        *,
        public_url: str = "",
        web_app_name: str = "",
    ) -> None:
        self.core = core
        self.contacts_ctrl = contacts_ctrl
        self.public_url = (public_url or "").strip().rstrip("/")
        self.web_app_name = (web_app_name or "").strip().strip("/")
        try:
            parsed = urlsplit(self.public_url)
            self.prefix = parsed.path.rstrip("/") if parsed.scheme else ""
        except ValueError:
            self.prefix = ""

        self._allowed_avatar_uids: OrderedDict[str, float] = OrderedDict()

    def _allow_avatar_uid(self, uid: str, *, ttl_sec: float = 7200.0) -> None:
        if not uid:
            return
        self._allowed_avatar_uids[uid] = time.monotonic() + max(0.0, float(ttl_sec))
        self._allowed_avatar_uids.move_to_end(uid)
        while len(self._allowed_avatar_uids) > 4096:
            self._allowed_avatar_uids.popitem(last=False)

    def prune_expired_caches(self, *, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else float(now)
        removed = 0
        for uid, exp in list(self._allowed_avatar_uids.items()):
            if ts >= exp:
                self._allowed_avatar_uids.pop(uid, None)
                removed += 1
        return removed

    @property
    def _bot_token(self) -> str:
        return str(getattr(self.core.config, "tg_bot_token", "") or "")

    def _cached_bot_username(self, explicit: str = "") -> str:
        return (explicit or getattr(self.core, "_bot_username_cache", "") or "").strip().lstrip("@")

    @staticmethod
    def resolve_entry(eid: str) -> str | None:
        return eid if eid in _DIR_TABS else None

    @property
    def _sig_salt(self) -> str:
        store = getattr(self.core, "store", None)
        fn = getattr(store, "get_webview_sig_salt", None)
        return str(fn() or "") if callable(fn) else ""

    def directory_link(
        self,
        *,
        tab: str = "main",
        bot_username: str = "",
        signed: bool = False,
    ) -> str:
        eid = tab if tab in _DIR_TABS else "main"
        bot_clean = self._cached_bot_username(bot_username)
        if not signed and self.web_app_name and bot_clean:
            return f"https://t.me/{bot_clean}/{quote(self.web_app_name)}?startapp={DIRECTORY_PREFIX}{eid}"
        sig = make_directory_sig(eid, self._bot_token, salt=self._sig_salt)
        return f"{self.public_url}/directory/{quote(eid)}?sig={sig}"

    def render_shell(self, eid: str, *, sig: str = "") -> web.Response:
        safe_eid = self.resolve_entry(eid) or ""
        raw_html = load_bytes("directory.html")
        return render_miniapp_shell(
            raw_html,
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialTab": safe_eid or "main",
            },
            allow_media=False,
            allow_same_origin_frames=True,
        )

    def register_routes(self, app: web.Application) -> None:
        prefixes = [""]
        if self.prefix:
            prefixes.append(self.prefix)
        for pfx in prefixes:
            app.router.add_get(f"{pfx}/directory/{{eid}}", self._handle_page)
            app.router.add_post(f"{pfx}/directory/{{eid}}/data", self._handle_data)
            app.router.add_get(f"{pfx}/directory/{{eid}}/avatar/{{wx_id}}", self._handle_avatar)

    def _authorize(
        self,
        eid: str,
        *,
        init_data: str = "",
        ticket: str = "",
        sig: str = "",
    ) -> str:
        if self.resolve_entry(eid) is None:
            return "通讯录链接无效或已过期"
        bot_token = self._bot_token
        salt = self._sig_salt
        owner = self.core.store.owner
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not owner or int(uid) != int(owner):
                    return "只有桥接账号本人可以查看通讯录"
                return ""
            if not (ticket and verify_handoff_ticket(ticket, f"d:{eid}", bot_token, salt=salt)) and not (
                sig and verify_directory_sig(sig, eid, bot_token, salt=salt)
            ):
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"d:{eid}", bot_token, salt=salt):
            return ""
        if sig and verify_directory_sig(sig, eid, bot_token, salt=salt):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开通讯录"

    async def _handle_page(self, request: web.Request) -> web.Response:
        return self.render_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _has_bound_chat(self, wx_id: str) -> bool:
        store = self.core.store
        if store.chat_for_thread(wx_id) is not None:
            return True
        if store.topic_for_thread(wx_id) is not None:
            return True
        return False

    def _avatar_url(self, eid: str, wx_id: str, ticket: str) -> str:
        return f"{self.prefix}/directory/{quote(eid)}/avatar/{quote(wx_id, safe='')}?ticket={quote(ticket, safe='')}"

    async def _load_all_data(
        self,
        *,
        force_refresh: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        if force_refresh or not self.core._contacts:
            with contextlib.suppress(Exception):
                await self.core.refresh_contacts()
        contacts = list(self.core._contacts.values())

        labels: list[dict[str, Any]] = []
        fetch_labels = getattr(self.core.wechat, "contact_labels", None)
        if callable(fetch_labels):
            with contextlib.suppress(Exception):
                for lb in (await fetch_labels()) or ():
                    if isinstance(lb, dict) and lb.get("id") is not None and lb.get("name"):
                        labels.append(
                            {
                                "id": int(lb["id"]),
                                "name": str(lb["name"]),
                                "sortOrder": int(lb.get("sort_order") or lb.get("sortOrder") or 0),
                            }
                        )

        raw_reqs: list[dict[str, Any]] = []
        fetch_reqs = getattr(self.core.wechat, "friend_requests", None)
        if callable(fetch_reqs):
            with contextlib.suppress(Exception):
                raw_reqs = list((await fetch_reqs(limit=100)) or ())

        return contacts, labels, raw_reqs

    def _format_friend_requests(
        self,
        raw_reqs: list[dict[str, Any]],
        eid: str,
        ticket: str,
    ) -> tuple[list[dict[str, Any]], int]:
        out: list[dict[str, Any]] = []
        pending_count = 0
        for r in raw_reqs:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("request_id") or r.get("id") or "").strip()
            peer_id = str(r.get("wxid") or r.get("peer_id") or r.get("fromusername") or "").strip()
            if not rid and not peer_id:
                continue
            existing = self.core._contacts.get(peer_id) if peer_id else None
            is_already_friend = bool(
                existing
                and not existing.get("is_group")
                and not existing.get("is_official_account")
                and existing.get("relation") == "friend"
                and not existing.get("delete_flag")
            )
            state_str = "contact" if is_already_friend else "pending"
            actionable = not is_already_friend
            if actionable:
                pending_count += 1
            raw_name = str(r.get("nickname") or (existing or {}).get("remark") or (existing or {}).get("nickname") or peer_id or rid).strip()
            greeting = str(r.get("greeting") or r.get("content") or r.get("message") or "").strip()
            if peer_id:
                self._allow_avatar_uid(peer_id)
            out.append(
                {
                    "id": rid or peer_id,
                    "peerId": peer_id,
                    "name": raw_name,
                    "nameRendered": convert_wechat_emojis(raw_name),
                    "message": greeting,
                    "messageRendered": convert_wechat_emojis(greeting),
                    "when": _rel_time_zh(r.get("create_time") or r.get("timestamp")),
                    "direction": "incoming",
                    "state": state_str,
                    "actionable": actionable,
                    "isWecom": is_openim_id(peer_id),
                    "canOpenContact": bool(peer_id and not is_group_id(peer_id)),
                    "avatarUrl": self._avatar_url(eid, peer_id, ticket) if peer_id else "",
                    "history": [],
                }
            )
        return out, pending_count

    def _build_snapshot(
        self,
        eid: str,
        ticket: str,
        contacts: list[dict[str, Any]],
        labels: list[dict[str, Any]],
        raw_reqs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self_wxid = str(self.core.store.get("self_wxid") or "").strip()
        skip_threads = getattr(self.core.config, "skip_threads", set()) or set()

        friends_out: list[dict[str, Any]] = []
        groups_out: list[dict[str, Any]] = []
        oa_out: list[dict[str, Any]] = []
        wecom_out: list[dict[str, Any]] = []
        blocked_out: list[dict[str, Any]] = []
        label_counts: dict[int, int] = {}
        allowed_uids: set[str] = set()

        for c in contacts:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("wxid") or "").strip()
            if not cid or cid == self_wxid or cid in _DIR_SYSTEM_IDS or cid in skip_threads:
                continue
            if cid.endswith("@stranger") or cid.endswith("@kefu.openim"):
                continue
            if c.get("delete_flag"):
                continue

            is_group = bool(c.get("is_group")) or is_group_id(cid)
            is_oa = bool(c.get("is_official_account")) or cid.startswith("gh_")
            is_wecom = bool(c.get("is_wecom")) or is_openim_id(cid)
            relation = str(c.get("relation") or "friend")
            nickname = str(c.get("nickname") or "").strip()
            remark = str(c.get("remark") or "").strip()
            alias = str(c.get("alias") or "").strip()
            name = remark or nickname or alias or cid
            name_rendered = convert_wechat_emojis(name)
            py_hint = _extract_py_hint(c)
            letter = _pinyin_letter(name, py_hint=py_hint)
            py_search = pinyin_initials(f"{name} {nickname} {alias}", py_hint=py_hint)
            av_url = self._avatar_url(eid, cid, ticket)
            allowed_uids.add(cid)

            if is_group:
                mcount = c.get("member_count")
                member_count = int(mcount) if isinstance(mcount, int) and mcount > 0 else None
                saved = bool(c.get("saved_to_contacts", True))
                groups_out.append(
                    {
                        "id": cid,
                        "name": name,
                        "nameRendered": name_rendered,
                        "remark": remark,
                        "memberCount": member_count,
                        "savedToContacts": saved,
                        "isWecom": cid.endswith("@im.chatroom"),
                        "muted": bool(c.get("is_muted")),
                        "folded": bool(c.get("is_folded")),
                        "hasChat": self._has_bound_chat(cid),
                        "avatarUrl": av_url,
                        "letter": letter,
                        "py": py_search,
                        "_sort": (0 if saved else 1, _pinyin_sort_key(name, py_hint=py_hint)),
                    }
                )
                continue

            if is_oa:
                if relation == "non_contact":
                    continue
                oa_meta = c.get("oa_info") if isinstance(c.get("oa_info"), dict) else {}
                oa_kind = str(oa_meta.get("kind") or "")
                if oa_kind not in ("subscription", "service", "other"):
                    oa_kind = ""
                verify_info = str(oa_meta.get("verify_info") or "").strip()
                sig_raw = str(c.get("signature") or "").strip()
                oa_out.append(
                    {
                        "id": cid,
                        "name": name,
                        "nameRendered": name_rendered,
                        "nickname": nickname,
                        "alias": alias,
                        "kind": oa_kind,
                        "followed": True,
                        "verified": bool(oa_meta.get("verified")),
                        "verifyInfo": verify_info,
                        "verifyInfoRendered": convert_wechat_emojis(verify_info) if verify_info else "",
                        "signature": sig_raw,
                        "signatureRendered": convert_wechat_emojis(sig_raw) if sig_raw else "",
                        "starred": bool(c.get("is_starred")),
                        "muted": bool(c.get("is_muted")),
                        "pinned": bool(c.get("is_pinned")),
                        "hasMenu": False,
                        "menuItemCount": 0,
                        "hasChat": self._has_bound_chat(cid),
                        "avatarUrl": av_url,
                        "letter": letter,
                        "py": py_search,
                        "_sort": (0 if c.get("is_starred") else 1, _pinyin_sort_key(name, py_hint=py_hint)),
                    }
                )
                continue

            if relation == "non_contact":
                continue

            is_starred = bool(c.get("is_starred"))
            is_blocked = bool(c.get("is_blocked"))
            company = str(c.get("organization") or "").strip()
            if not company and isinstance(c.get("wecom_info"), dict):
                company = str(c["wecom_info"].get("company") or "").strip()

            if is_blocked:
                blocked_out.append(
                    {
                        "id": cid,
                        "name": name,
                        "nameRendered": name_rendered,
                        "nickname": nickname,
                        "remark": remark,
                        "alias": alias,
                        "company": company,
                        "isWecom": is_wecom,
                        "starred": is_starred,
                        "blocked": True,
                        "avatarUrl": av_url,
                        "letter": letter,
                        "py": py_search,
                        "_sort": _pinyin_sort_key(name, py_hint=py_hint),
                    }
                )
                continue

            if is_wecom:
                wecom_out.append(
                    {
                        "id": cid,
                        "name": name,
                        "nameRendered": name_rendered,
                        "nickname": nickname,
                        "remark": remark,
                        "company": company,
                        "starred": is_starred,
                        "blocked": False,
                        "hasChat": self._has_bound_chat(cid),
                        "avatarUrl": av_url,
                        "letter": letter,
                        "py": py_search,
                        "_sort": _pinyin_sort_key(name, py_hint=py_hint),
                    }
                )
                continue

            privacy = c.get("privacy") if isinstance(c.get("privacy"), dict) else {}
            chats_only = bool(privacy.get("chatsOnly"))
            lids: list[int] = []
            for lb in c.get("labels") or ():
                if isinstance(lb, dict) and lb.get("id") is not None:
                    lid = int(lb["id"])
                    if lid not in lids:
                        lids.append(lid)
                        label_counts[lid] = label_counts.get(lid, 0) + 1

            friends_out.append(
                {
                    "id": cid,
                    "name": name,
                    "nameRendered": name_rendered,
                    "nickname": nickname,
                    "remark": remark,
                    "alias": alias,
                    "letter": letter,
                    "py": py_search,
                    "chatsOnly": chats_only,
                    "starred": is_starred,
                    "blocked": False,
                    "labelIds": lids,
                    "avatarUrl": av_url,
                    "_sort": _pinyin_sort_key(name, py_hint=py_hint),
                }
            )

        for bucket in (friends_out, groups_out, oa_out, wecom_out, blocked_out):
            bucket.sort(key=lambda item: item["_sort"])
            for item in bucket:
                item.pop("_sort", None)

        labels_out = [
            {
                "id": lb["id"],
                "name": lb["name"],
                "sortOrder": lb["sortOrder"],
                "count": label_counts.get(lb["id"], 0),
            }
            for lb in sorted(labels, key=lambda x: (x["sortOrder"], x["id"]))
        ]

        _, pending_reqs = self._format_friend_requests(raw_reqs, eid, ticket)
        for uid in allowed_uids:
            self._allow_avatar_uid(uid)

        chats_only_count = sum(1 for f in friends_out if f["chatsOnly"])
        saved_groups_count = sum(1 for g in groups_out if g["savedToContacts"])
        folded_groups_count = sum(1 for g in groups_out if g["folded"])
        starred_count = sum(1 for f in friends_out if f["starred"]) + sum(1 for w in wecom_out if w["starred"])

        return {
            "friends": friends_out,
            "groups": groups_out,
            "labels": labels_out,
            "labelsRefreshPending": False,
            "officialAccounts": oa_out,
            "wecom": wecom_out,
            "blocked": blocked_out,
            "summaryGroups": False,
            "groupsEnriching": False,
            "partial": False,
            "capabilities": dict(_ZERO_INJECT_CAPABILITIES),
            "counts": {
                "friends": len(friends_out),
                "starred": starred_count,
                "blocked": len(blocked_out),
                "pendingRequests": pending_reqs,
                "chatsOnly": chats_only_count,
                "groups": len(groups_out),
                "savedGroups": saved_groups_count,
                "foldedGroups": folded_groups_count,
                "labels": len(labels_out),
                "oa": len(oa_out),
                "wecom": len(wecom_out),
            },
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

        ticket = make_stable_handoff_ticket(f"d:{eid}", self._bot_token, ticket_in, salt=self._sig_salt)
        use_signed = should_sign_inapp_nav(init_data, sig_in, self._bot_token)
        action = str(payload.get("action") or "get").strip()

        if action in ("get", "sync_contacts", "label_refresh"):
            force = action in ("sync_contacts", "label_refresh")
            contacts, labels, raw_reqs = await self._load_all_data(force_refresh=force)
            snap = self._build_snapshot(eid, ticket, contacts, labels, raw_reqs)
            res: dict[str, Any] = {"ticket": ticket, **snap}
            if action == "sync_contacts":
                res["message"] = f"已刷新通讯录（{snap['counts']['friends']} 位好友）"
            elif action == "label_refresh":
                res["message"] = "已刷新本地标签"
            return web.json_response(res, headers={"Cache-Control": "no-store"})

        if action == "requests":
            _, _, raw_reqs = await self._load_all_data(force_refresh=False)
            reqs_out, pending = self._format_friend_requests(raw_reqs, eid, ticket)
            return web.json_response(
                {"ticket": ticket, "requests": reqs_out, "pendingRequests": pending},
                headers={"Cache-Control": "no-store"},
            )

        if action == "accept_request":
            rid = str(payload.get("requestId") or "").strip()
            if not rid:
                return web.json_response(
                    {"error": "缺少好友请求 ID"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            _, _, raw_reqs = await self._load_all_data(force_refresh=False)
            hit = next(
                (r for r in raw_reqs if str(r.get("request_id") or r.get("wxid") or "") == rid),
                None,
            )
            try:
                await self.core.wechat.accept_friend(
                    request_id=str((hit or {}).get("request_id") or rid),
                    wxid=str((hit or {}).get("wxid") or ""),
                    nickname=str((hit or {}).get("nickname") or ""),
                    greeting=str((hit or {}).get("greeting") or ""),
                )
            except Exception as exc:
                return web.json_response(
                    {"error": f"通过好友申请失败：{exc}"},
                    status=500,
                    headers={"Cache-Control": "no-store"},
                )
            contacts, labels, fresh_reqs = await self._load_all_data(force_refresh=True)
            snap = self._build_snapshot(eid, ticket, contacts, labels, fresh_reqs)
            reqs_out, _ = self._format_friend_requests(fresh_reqs, eid, ticket)
            return web.json_response(
                {"ticket": ticket, "ok": True, "message": "已通过好友申请", "requests": reqs_out, **snap},
                headers={"Cache-Control": "no-store"},
            )

        if action == "open_contact":
            uid = str(payload.get("uid") or "").strip()
            if not uid or is_group_id(uid):
                return web.json_response(
                    {"error": "无效的联系人 ID"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            page_url = self.contacts_ctrl.embedded_page_url(uid, signed=use_signed)
            return web.json_response(
                {"ticket": ticket, "pageUrl": page_url},
                headers={"Cache-Control": "no-store"},
            )

        if action == "open_chat":
            wx_id = str(payload.get("wxId") or "").strip()
            if not wx_id:
                return web.json_response(
                    {"error": "缺少会话 ID"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            c = self.core._contacts.get(wx_id) or {}
            is_grp = bool(c.get("is_group")) or is_group_id(wx_id)
            is_oa = bool(c.get("is_official_account")) or wx_id.startswith("gh_")
            fallback_name = str(payload.get("name") or "").strip() or self.core.contact_display_name(wx_id, fallback=wx_id)
            try:
                tg_chat, tg_topic = await self.core.resolve_target(
                    wx_id,
                    is_group=is_grp,
                    is_official_account=is_oa,
                    fallback_name=fallback_name,
                )
            except Exception as exc:
                return web.json_response(
                    {"error": f"打开 Telegram 会话失败：{exc}"},
                    status=500,
                    headers={"Cache-Control": "no-store"},
                )
            resolver = getattr(self.core, "resolve_chat_jump_url", None)
            if callable(resolver):
                chat_url = (await resolver(tg_chat, tg_topic, wx_thread=wx_id)) or ""
            else:
                from ..formatting import format_telegram_jump_url

                chat_url = format_telegram_jump_url(tg_chat, tg_topic) or ""
            msg = "正在打开 Telegram 会话…" if chat_url else "已创建 Telegram 会话，请在聊天列表中打开"
            return web.json_response(
                {"ticket": ticket, "ok": True, "chatUrl": chat_url, "message": msg},
                headers={"Cache-Control": "no-store"},
            )

        if action == "oa_detail":
            uid = str(payload.get("uid") or "").strip()
            if not uid:
                return web.json_response(
                    {"error": "缺少公众号 ID"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            if payload.get("refresh") or uid not in self.core._contacts:
                with contextlib.suppress(Exception):
                    await self.core.refresh_contacts()
            c = self.core._contacts.get(uid)
            if not c:
                return web.json_response(
                    {"error": "未找到该公众号资料"},
                    status=404,
                    headers={"Cache-Control": "no-store"},
                )
            oa_meta = c.get("oa_info") if isinstance(c.get("oa_info"), dict) else {}
            name = str(c.get("remark") or c.get("nickname") or uid).strip()
            verify_info = str(oa_meta.get("verify_info") or "").strip()
            sig_raw = str(c.get("signature") or "").strip()
            self._allow_avatar_uid(uid)
            oa_obj = {
                "id": uid,
                "name": name,
                "nameRendered": convert_wechat_emojis(name),
                "nickname": str(c.get("nickname") or "").strip(),
                "alias": str(c.get("alias") or "").strip(),
                "kind": str(oa_meta.get("kind") or ""),
                "followed": True,
                "verified": bool(oa_meta.get("verified")),
                "verifyInfo": verify_info,
                "verifyInfoRendered": convert_wechat_emojis(verify_info) if verify_info else "",
                "signature": sig_raw,
                "signatureRendered": convert_wechat_emojis(sig_raw) if sig_raw else "",
                "starred": bool(c.get("is_starred")),
                "muted": bool(c.get("is_muted")),
                "pinned": bool(c.get("is_pinned")),
                "hasMenu": False,
                "buttons": [],
                "hasChat": self._has_bound_chat(uid),
                "avatarUrl": self._avatar_url(eid, uid, ticket),
            }
            return web.json_response(
                {"ticket": ticket, "oa": oa_obj},
                headers={"Cache-Control": "no-store"},
            )

        return web.json_response(
            {"error": "当前 Linux 微信零注入模式暂不支持该操作"},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        wx_id = request.match_info["wx_id"]
        ticket = request.query.get("ticket", "")
        if self.resolve_entry(eid) is None:
            return web.Response(status=404)
        if not verify_handoff_ticket(ticket, f"d:{eid}", self._bot_token, salt=self._sig_salt):
            return web.Response(status=403)
        if wx_id not in self._allowed_avatar_uids and wx_id not in self.core._contacts:
            return web.Response(status=403)
        res = await self.contacts_ctrl.get_avatar_bytes(wx_id)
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
