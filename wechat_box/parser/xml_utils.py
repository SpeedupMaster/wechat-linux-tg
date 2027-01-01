"""Safe XML parsing, system/friend-request/VoIP text helpers, and canonical message payload builders."""

from __future__ import annotations

import hashlib
import html
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

from wechat_box.sqlcipher_pool import decompress_wcdb_field

_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_UNESCAPED_AMP_RE = re.compile(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)")
_GROUP_PREFIX_RE = re.compile(r"^([a-zA-Z0-9_@.-]{3,80}):\r?\n(.*)$", re.DOTALL)
_PAT_TOKEN_RE = re.compile(r"\$\{([^}]+)\}")
_SYSMSG_TMPL_VAR_RE = re.compile(r"\$([^$\s]{1,64})\$")
_WX_SYS_INLINE_TAG_RE = re.compile(r"<(a|_wc_custom_link_)\b[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_DURATION_MMSS_RE = re.compile(r"\b(\d{1,3}:\d{2}(?::\d{2})?)\b")

_WECHAT_TYPE_NAMES: dict[int, str] = {
    1: "text",
    3: "image",
    34: "voice",
    37: "friend_request",
    42: "card",
    43: "video",
    47: "sticker",
    48: "location",
    49: "link",
    50: "call",
    62: "video",
    66: "card",
    67: "card",
    10000: "system",
    10002: "system",
}

_FRIEND_SCENE_LABELS: dict[int, str] = {
    1: "QQ号搜索",
    2: "邮箱搜索",
    3: "微信号搜索",
    4: "QQ好友",
    6: "单向好友添加",
    8: "群聊添加",
    10: "手机通讯录",
    13: "手机通讯录",
    14: "群聊添加",
    15: "手机号搜索",
    17: "名片分享",
    18: "附近的人",
    22: "摇一摇",
    25: "漂流瓶",
    30: "扫一扫",
}


def safe_parse_xml(xml_text: str) -> ET.Element | None:
    """Safely parse WeChat XML after sanitizing control characters, DOCTYPE/ENTITY, and bare ampersands."""
    if not xml_text or len(xml_text) > 512 * 1024:
        return None
    cleaned = _CTRL_CHARS_RE.sub("", xml_text).strip()
    if not cleaned:
        return None
    xml_start = cleaned.find("<")
    if xml_start > 0:
        cleaned = cleaned[xml_start:]
    if not cleaned.startswith("<"):
        return None
    low_head = cleaned[:256].lower()
    if "<!doctype" in low_head or "<!entity" in low_head:
        return None
    try:
        return ET.fromstring(cleaned)
    except ET.ParseError:
        sanitized = _UNESCAPED_AMP_RE.sub("&amp;", cleaned)
        try:
            return ET.fromstring(sanitized)
        except ET.ParseError:
            return None


def _xml_text(elem: ET.Element | None, path: str, default: str = "") -> str:
    if elem is None:
        return default
    node = elem.find(path)
    if node is None or node.text is None:
        return default
    return node.text.strip()


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _format_region(country: str, province: str, city: str) -> str:
    parts: list[str] = []
    c_clean = (country or "").strip()
    if c_clean and c_clean.upper() not in ("CN", "CHN", "CHINA") and c_clean != "中国":
        parts.append(c_clean)
    for token in (province, city):
        t = (token or "").strip()
        if t and t not in parts:
            parts.append(t)
    return " ".join(parts)


def _is_clean_token(val: str, *, max_len: int = 256) -> bool:
    return bool(val) and len(val) <= max_len and not any(ch.isspace() or ord(ch) < 32 for ch in val)


def split_group_sender_prefix(content: str, *, is_group: bool) -> tuple[str, str]:
    """Strip leading `<wxid>:\\n` prefix from group message content."""
    if not is_group or not content:
        return "", content
    m = _GROUP_PREFIX_RE.match(content)
    if not m:
        return "", content
    candidate_wxid = m.group(1)
    if "<" in candidate_wxid or ">" in candidate_wxid:
        return "", content
    return candidate_wxid, m.group(2)


def parse_mentions_from_msgsource(msgsource: str | bytes | None) -> list[str]:
    """Extract `@` mentioned wxids from `<msgsource><atuserlist>`."""
    if not msgsource:
        return []
    if isinstance(msgsource, bytes):
        decompressed = decompress_wcdb_field(msgsource)
        if isinstance(decompressed, bytes):
            text = decompressed.decode("utf-8", errors="ignore")
        else:
            text = decompressed or ""
    else:
        text = msgsource

    root = safe_parse_xml(text)
    if root is None:
        return []

    raw_list = _xml_text(root, "atuserlist")
    if not raw_list and root.tag == "atuserlist" and root.text:
        raw_list = root.text.strip()
    if not raw_list:
        return []

    seen: set[str] = set()
    mentions: list[str] = []
    for item in raw_list.split(","):
        wxid = item.strip()
        if wxid and wxid not in seen:
            seen.add(wxid)
            mentions.append(wxid)
    return mentions


def parse_friend_request_xml(
    xml_text: str,
    *,
    local_id: int = 0,
    svr_id: str = "",
    create_time: int = 0,
    fallback_wxid: str = "",
) -> dict[str, Any] | None:
    """Parse WeChat `local_type=37` / `fmessage_msginfo` friend verification `<msg .../>` XML."""
    root = safe_parse_xml(xml_text)
    if root is None:
        return None
    msg_child = root.find("msg")
    attrib = root.attrib if root.tag == "msg" else (msg_child.attrib if msg_child is not None else {})
    if not attrib:
        return None

    opcode = _safe_int(attrib.get("opcode"), 2)
    if opcode not in (0, 2):
        return None

    wxid = (attrib.get("fromusername") or fallback_wxid or "").strip()
    enc_user = (attrib.get("encryptusername") or "").strip()
    ticket = (attrib.get("ticket") or "").strip()
    if not wxid and not enc_user:
        return None
    effective_wxid = wxid or enc_user

    nickname = (attrib.get("fromnickname") or attrib.get("nickname") or effective_wxid).strip()
    alias = (attrib.get("alias") or "").strip()
    greeting = (attrib.get("content") or "").strip()
    scene = _safe_int(attrib.get("scene"), 0)
    scene_label = _FRIEND_SCENE_LABELS.get(scene, f"场景 {scene}" if scene > 0 else "好友申请")
    region = _format_region(
        attrib.get("country", ""),
        attrib.get("province", ""),
        attrib.get("city", ""),
    )
    signature = (attrib.get("sign") or "").strip()
    avatar_url = (attrib.get("bigheadimgurl") or attrib.get("smallheadimgurl") or "").strip()
    chatroom_wxid = (attrib.get("chatroomusername") or "").strip()

    dedup_basis = f"{effective_wxid}:{ticket or svr_id or create_time or local_id}"
    req_id = f"fr_{hashlib.sha256(dedup_basis.encode('utf-8')).hexdigest()[:16]}"

    out: dict[str, Any] = {
        "request_id": req_id,
        "dedup_key": dedup_basis,
        "wxid": effective_wxid,
        "alias": alias,
        "nickname": nickname,
        "greeting": greeting,
        "scene": scene,
        "scene_label": scene_label,
        "region": region,
        "signature": signature,
        "avatar_url": avatar_url,
        "ticket": ticket,
        "encrypt_username": enc_user,
        "opcode": opcode,
        "local_id": int(local_id),
        "svr_id": str(svr_id),
        "create_time": int(create_time),
    }
    if chatroom_wxid:
        out["chatroom_wxid"] = chatroom_wxid
    return out


def _format_pat_template(
    template: str,
    sender_name_resolver: Callable[[str], str] | None = None,
) -> str:
    def _replace(match: re.Match[str]) -> str:
        wxid = match.group(1).strip()
        if sender_name_resolver is not None:
            resolved = sender_name_resolver(wxid)
            if resolved:
                return resolved
        return wxid

    return _PAT_TOKEN_RE.sub(_replace, template).strip()


def parse_wx_system_text(
    raw: str,
    *,
    sender_name_resolver: Callable[[str], str] | None = None,
) -> str | None:
    """Render displayable `10000` / `10002` WeChat system text, or `None` for non-displayable control XML."""
    text = (raw or "").strip()
    if not text:
        return None

    if text.startswith("<?xml"):
        xml_idx = text.find("<sysmsg")
        if xml_idx > 0:
            text = text[xml_idx:]

    if text.startswith("<sysmsg"):
        root = safe_parse_xml(text)
        if root is None or root.tag != "sysmsg":
            return None
        stype = (root.attrib.get("type") or "").strip().lower()
        if stype == "paymsg":
            raw_notice = _xml_text(root, "content") or _xml_text(root, "paymsg/content")
            if not raw_notice:
                return None
            cleaned = _WX_SYS_INLINE_TAG_RE.sub(r"\2", raw_notice)
            cleaned = html.unescape(_HTML_TAG_RE.sub("", cleaned)).strip()
            return cleaned or None
        if stype != "sysmsgtemplate":
            return None

        content_tmpl = root.find(".//content_template")
        if content_tmpl is None:
            return None
        tmpl = _xml_text(content_tmpl, "template")
        plain = _xml_text(content_tmpl, "plain")
        if tmpl:
            links: dict[str, str] = {}
            link_list = content_tmpl.find("link_list")
            if link_list is not None:
                for link in link_list.findall("link"):
                    lname = (link.attrib.get("name") or "").strip()
                    if not lname:
                        continue
                    if (link.attrib.get("hidden") or "").strip() == "1":
                        links[lname] = ""
                        continue
                    mlist = link.find("memberlist")
                    if mlist is not None:
                        names: list[str] = []
                        for member in mlist.findall("member"):
                            uid = _xml_text(member, "username")
                            nick = _xml_text(member, "nickname")
                            resolved = ""
                            if uid and sender_name_resolver is not None:
                                cand = (sender_name_resolver(uid) or "").strip()
                                if cand and cand != uid:
                                    resolved = cand
                            label = resolved or nick or uid
                            if label:
                                names.append(label)
                        sep_node = link.find("separator")
                        sep = sep_node.text if (sep_node is not None and sep_node.text) else "、"
                        links[lname] = sep.join(names)
                    else:
                        title_val = _xml_text(link, "title") or _xml_text(link, "nickname")
                        uid_val = _xml_text(link, "username")
                        if not title_val and uid_val and sender_name_resolver is not None:
                            title_val = (sender_name_resolver(uid_val) or "").strip()
                        links[lname] = title_val or uid_val
            rendered = _SYSMSG_TMPL_VAR_RE.sub(lambda m: links.get(m.group(1), ""), tmpl)
            rendered = re.sub(r"[ \t]{2,}", " ", html.unescape(rendered)).strip()
            return rendered or (html.unescape(plain).strip() or None)
        return html.unescape(plain).strip() or None

    cleaned = _WX_SYS_INLINE_TAG_RE.sub(r"\2", text)
    cleaned = html.unescape(_HTML_TAG_RE.sub("", cleaned)).strip()
    return cleaned or None


def _parse_voip_call_record(body: str, packed_strings: list[str]) -> dict[str, str]:
    """Parse `Type 50` 1-on-1 VoIP voice/video call record XML or bubble text."""
    media_kind = "voice"
    detail = ""
    raw = (body or "").strip()

    if "<" in raw:
        root = safe_parse_xml(raw)
        if root is not None:
            bubble = root.find(".//VoIPBubbleMsg")
            if bubble is None and root.tag == "VoIPBubbleMsg":
                bubble = root
            if bubble is not None:
                detail = _xml_text(bubble, "msg")
                rt = _xml_text(bubble, "room_type")
                if rt == "0":
                    media_kind = "video"
                elif rt == "1":
                    media_kind = "voice"
            else:
                inv_type = (
                    _xml_text(root, "invitetype")
                    or _xml_text(root, "invite_type")
                    or _xml_text(root, ".//invitetype")
                    or _xml_text(root, ".//invite_type")
                )
                if inv_type == "0":
                    media_kind = "video"
                elif inv_type == "1":
                    media_kind = "voice"
                raw_status = _xml_text(root, "status") or _xml_text(root, ".//status")
                status_label = {
                    "1": "未接听",
                    "2": "已取消",
                    "3": "已拒绝",
                    "4": "通话结束",
                }.get(raw_status, raw_status)
                detail = _xml_text(root, "msg") or status_label

    combined_hints = " ".join([raw, *packed_strings])
    if "voip_content_video" in combined_hints or "视频通话" in combined_hints:
        media_kind = "video"
    elif "voip_content_voice" in combined_hints or "语音通话" in combined_hints:
        media_kind = "voice"

    has_ctrl_bytes = any((ord(ch) < 32 and ch not in "\t\r\n") or ch == "\ufffd" for ch in raw)
    if not detail and has_ctrl_bytes:
        for s in packed_strings:
            if (
                any(k in s for k in ("通话时长", "聊天时长", "取消", "拒绝", "无应答", "未接", "忙线", "其他设备"))
                or _DURATION_MMSS_RE.search(s)
            ):
                detail = s.strip()
                break

    if not detail:
        stripped = html.unescape(_HTML_TAG_RE.sub(" ", raw)).strip()
        stripped = "".join(ch for ch in stripped if (ord(ch) >= 32 or ch in " \t") and ch != "\ufffd").strip()
        for tok in ("voip_content_video", "voip_content_voice"):
            stripped = stripped.replace(tok, "").strip(" :\t\r\n")
        if stripped:
            detail = stripped
        else:
            for s in packed_strings:
                if (
                    any(k in s for k in ("通话时长", "聊天时长", "取消", "拒绝", "无应答", "未接", "忙线", "其他设备"))
                    or _DURATION_MMSS_RE.search(s)
                ):
                    detail = s.strip()
                    break

    detail = " ".join(detail.split())
    dur_m = _DURATION_MMSS_RE.search(detail)
    duration_text = dur_m.group(1) if dur_m else ""
    if duration_text:
        status = "completed"
    elif "拒绝" in detail:
        status = "rejected"
    elif "取消" in detail:
        status = "cancelled"
    elif any(k in detail for k in ("无应答", "未接", "忙线")):
        status = "missed"
    else:
        status = "ended"

    return {
        "media": media_kind,
        "status": status,
        "duration_text": duration_text,
        "text": detail or ("通话结束" if status == "ended" else detail),
    }


def _base_payload(
    *,
    thread_id: str,
    local_id: int,
    svr_id: str,
    create_time: int,
    is_sender: bool,
    sender_id: str,
    sender_name: str,
    msg_type: str,
    text: str = "",
    quote: dict[str, Any] | None = None,
    mentions: list[str] | None = None,
    media: dict[str, Any] | None = None,
    link: dict[str, Any] | None = None,
    card: dict[str, Any] | None = None,
    location: dict[str, Any] | None = None,
    chat_history: dict[str, Any] | None = None,
    payment: dict[str, Any] | None = None,
    payment_notice: dict[str, Any] | None = None,
    call: dict[str, Any] | None = None,
    channels: dict[str, Any] | None = None,
    note: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "msg_uid": f"{thread_id}:{local_id}",
        "thread_id": thread_id,
        "is_group": thread_id.endswith("@chatroom"),
        "is_official_account": thread_id.startswith("gh_"),
        "local_id": int(local_id),
        "svr_id": str(svr_id),
        "create_time": int(create_time),
        "is_sender": bool(is_sender),
        "sender_id": sender_id,
        "sender_name": sender_name,
        "msg_type": msg_type,
        "text": text,
        "quote": quote,
        "mentions": list(mentions or []),
        "media": media,
        "link": link,
        "card": card,
        "location": location,
        "chat_history": chat_history,
        "payment": payment,
    }
    if payment_notice is not None:
        out["payment_notice"] = payment_notice
    if call is not None:
        out["call"] = call
    if channels is not None:
        out["channels"] = channels
    if note is not None:
        out["note"] = note
    return out
