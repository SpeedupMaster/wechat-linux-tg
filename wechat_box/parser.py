"""WeChat 4.x WCDB message parser (XML + zero-codegen Wire Protobuf).

Parses raw WCDB `Msg_<md5>` rows into the canonical `message.created`, `message.revoked`,
and `message.ignored` event payloads expected by `wechatd` and `tg-bridge`.
"""

from __future__ import annotations

import hashlib
import html
import mimetypes
import re
import struct
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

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
    attrib = root.attrib if root.tag == "msg" else (root.find("msg").attrib if root.find("msg") is not None else {})
    if not attrib:
        return None

    opcode = _safe_int(attrib.get("opcode"), 2)
    # opcode 2 (or 0/unset) = incoming friend verification request; opcode 1/3 = outbound/already-added notice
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

_RECORD_DATATYPE_NAMES: dict[str, str] = {
    "1": "text",
    "2": "image",
    "3": "voice",
    "4": "video",
    "5": "link",
    "6": "location",
    "7": "music",
    "8": "file",
    "15": "video",
    "16": "card",
    "17": "chat_history",
    "19": "miniprogram",
    "21": "note",
    "22": "video_channel",
    "23": "channels_live",
    "29": "music",
    "37": "sticker",
}

_RECORD_TYPE_LABELS_ZH: dict[str, str] = {
    "image": "[图片]",
    "voice": "[语音]",
    "video": "[视频]",
    "link": "[链接]",
    "location": "[位置]",
    "music": "[音乐]",
    "file": "[文件]",
    "card": "[名片]",
    "chat_history": "[聊天记录]",
    "miniprogram": "[小程序]",
    "note": "[收藏笔记]",
    "video_channel": "[视频号]",
    "channels_live": "[视频号直播]",
    "sticker": "[动画表情]",
}


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    length = len(buf)
    while pos < length:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("Malformed protobuf varint (>10 bytes)")
    raise ValueError("Truncated protobuf varint")


def parse_protobuf_fields(data: bytes) -> dict[int, list[int | bytes]]:
    """Zero-codegen Protobuf wire-format decoder returning `{field_number: [values...]}`."""
    fields: dict[int, list[int | bytes]] = {}
    pos = 0
    length = len(data)

    while pos < length:
        tag, pos = _read_varint(data, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            raise ValueError(f"Invalid protobuf field number {field_num}")

        if wire_type == 0:
            val, pos = _read_varint(data, pos)
            fields.setdefault(field_num, []).append(val)
        elif wire_type == 1:
            if pos + 8 > length:
                raise ValueError("Truncated 64-bit protobuf field")
            val = struct.unpack_from("<Q", data, pos)[0]
            pos += 8
            fields.setdefault(field_num, []).append(val)
        elif wire_type == 2:
            size, pos = _read_varint(data, pos)
            if size < 0 or pos + size > length:
                raise ValueError("Truncated length-delimited protobuf field")
            raw = data[pos : pos + size]
            pos += size
            fields.setdefault(field_num, []).append(raw)
        elif wire_type == 5:
            if pos + 4 > length:
                raise ValueError("Truncated 32-bit protobuf field")
            val = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            fields.setdefault(field_num, []).append(val)
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}")

    return fields


def _is_printable_utf8(raw: bytes) -> str | None:
    if not raw or b"\x00" in raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(ord(ch) < 32 and ch not in ("\n", "\r", "\t") for ch in text):
        return None
    return text


def extract_protobuf_strings(data: bytes, *, max_depth: int = 4) -> list[str]:
    """Recursively extract UTF-8 strings from a wire-format Protobuf buffer."""
    out: list[str] = []
    if not data or max_depth <= 0:
        return out
    try:
        fields = parse_protobuf_fields(data)
    except ValueError:
        return out

    for values in fields.values():
        for val in values:
            if not isinstance(val, bytes):
                continue
            text = _is_printable_utf8(val)
            nested: list[str] = []
            nested_fields: dict[int, list[Any]] = {}
            if max_depth > 1 and len(val) >= 2:
                try:
                    nested_fields = parse_protobuf_fields(val)
                    nested = extract_protobuf_strings(val, max_depth=max_depth - 1)
                except ValueError:
                    nested = []
            is_nested_pb = bool(nested) and (
                text is None
                or len(nested) > 1
                or sum(len(v) for v in nested_fields.values()) > 1
                or any(ch in val for ch in (0x08, 0x0A, 0x12, 0x1A))
                or val[0] in (0x22, 0x2A, 0x3A)
                or (val[1] == 0x20 and all(1 <= k <= 15 for k in nested_fields))
            )
            if is_nested_pb:
                out.extend(nested)
            elif text is not None:
                out.append(text)
    return out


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


def extract_media_hints_from_packed_info(packed_info: bytes | str | None) -> dict[str, Any]:
    """Extract local path / filename / md5 / msgsource / raw strings from WCDB `packed_info_data` / `BytesExtra`."""
    hints: dict[str, Any] = {"paths": [], "md5": "", "md5s": [], "msgsource": "", "strings": []}
    if not packed_info:
        return hints

    data = decompress_wcdb_field(packed_info)
    strings: list[str] = []
    if isinstance(data, str):
        strings.append(data)
    elif isinstance(data, bytes):
        strings.extend(extract_protobuf_strings(data))
        if not strings:
            decoded = _is_printable_utf8(data)
            if decoded:
                strings.append(decoded)

    md5_re = re.compile(r"^[0-9a-fA-F]{32}$")
    media_ext_re = re.compile(
        r"\.(?:dat|jpg|jpeg|png|gif|webp|wxgf|bmp|mp4|mov|silk|aud|amr|mp3|m4a|pdf|zip|docx?|xlsx?|pptx?|txt|bin)$",
        re.IGNORECASE,
    )
    for s in strings:
        st = s.strip()
        if not st:
            continue
        if len(hints["strings"]) < 16:
            hints["strings"].append(st)
        if "<msgsource" in st:
            hints["msgsource"] = st
        elif md5_re.fullmatch(st):
            low = st.lower()
            if not hints["md5"]:
                hints["md5"] = low
            if low not in hints["md5s"]:
                hints["md5s"].append(low)
        elif ("/" in st or "\\" in st or media_ext_re.search(st)) and not st.startswith("http"):
            if st not in hints["paths"]:
                hints["paths"].append(st)
    return hints


def extract_voice_transcript(packed_info: bytes | str | None) -> dict[str, str] | None:
    """Decode official WeChat 4.x voice-to-text state from WCDB `packed_info_data` Field 5.

    Wire layout in `Msg_<md5>.packed_info_data`:
    - Outer Field 5 (wire_type=2, embedded message; repeated chunks are concatenated):
      - Subfield 1 (varint): status (`1` = pending/in-progress, `2` = done, `3` = failed)
      - Subfield 2 (bytes): UTF-8 transcribed text
    """
    if not packed_info:
        return None
    data = decompress_wcdb_field(packed_info)
    if isinstance(data, str):
        raw_bytes = data.encode("utf-8")
    elif isinstance(data, bytes):
        raw_bytes = data
    else:
        return None
    if not raw_bytes:
        return None
    try:
        outer = parse_protobuf_fields(raw_bytes)
    except ValueError:
        return None

    chunks = [v for v in outer.get(5, ()) if isinstance(v, bytes)]
    if not chunks:
        return None
    try:
        inner = parse_protobuf_fields(b"".join(chunks))
    except ValueError:
        return None

    status_vals = [v for v in inner.get(1, ()) if isinstance(v, int)]
    status_code = status_vals[-1] if status_vals else 0
    text_vals = [v for v in inner.get(2, ()) if isinstance(v, bytes)]
    text = text_vals[-1].decode("utf-8", errors="replace").strip() if text_vals else ""

    if text:
        return {"status": "done", "text": text}
    if status_code in (2, 3):
        return {"status": "failed", "text": ""}
    if status_code == 1:
        return {"status": "pending", "text": ""}
    return None


def _infer_link_app_name(url: str, source_name: str, app_name: str, source_wxid: str) -> str:
    host = urlparse(url).netloc.lower() if url else ""
    if "mp.weixin.qq.com" in host or source_wxid.startswith("gh_"):
        return app_name or "微信公众号"
    if any(d in host for d in ("bilibili.com", "b23.tv", "bili2233.cn")):
        return "哔哩哔哩"
    if any(d in host for d in ("douyin.com", "iesdouyin.com")):
        return "抖音"
    if any(d in host for d in ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "rednote.com")):
        return "小红书"
    if any(d in host for d in ("kuaishou.com", "kuaishouapp.com")):
        return "快手"
    return app_name or source_name or ""


def _clean_record_non_text_xml(item_type: str, raw: str) -> str:
    """Prevent embedded XML payloads (such as datatype=16 contact-card `<msg .../>`) from leaking as raw text."""
    s = (raw or "").strip()
    if not s or item_type == "text":
        return raw or ""
    unesc = html.unescape(s).strip()
    for candidate in (s, unesc):
        if candidate.startswith("<") and candidate.endswith(">"):
            if item_type == "card":
                card_node = safe_parse_xml(candidate)
                if card_node is not None:
                    nick = (
                        card_node.attrib.get("nickname")
                        or card_node.attrib.get("nick_name")
                        or card_node.attrib.get("alias")
                        or card_node.attrib.get("username")
                        or ""
                    ).strip()
                    if nick:
                        return f"[名片] {nick}"
            return ""
    return raw or ""


def _is_clean_token(val: str, *, max_len: int = 256) -> bool:
    return bool(val) and len(val) <= max_len and not any(ch.isspace() or ord(ch) < 32 for ch in val)


def _parse_chat_history_record(record_root: ET.Element | None, *, depth: int = 0, max_depth: int = 4) -> dict[str, Any]:
    title = _xml_text(record_root, "title") if record_root is not None else ""
    desc = _xml_text(record_root, "desc") if record_root is not None else ""
    items: list[dict[str, Any]] = []
    if record_root is None:
        return {"title": title, "desc": desc, "items": items}

    datalist = record_root.find("datalist")
    data_nodes = datalist.findall("dataitem") if datalist is not None else record_root.findall(".//datalist/dataitem")
    for item in data_nodes:
        datatype = item.attrib.get("datatype", "1")
        has_nested_xml = item.find("recordxml") is not None or item.find("recordinfo") is not None
        item_type = "chat_history" if has_nested_xml else _RECORD_DATATYPE_NAMES.get(datatype, "text")
        sender = (
            _xml_text(item, "sourcename")
            or _xml_text(item, "displayname")
            or _xml_text(item, "dataitemsource/sourcename")
            or _xml_text(item, "dataitemsource/displayname")
        )
        time_str = _xml_text(item, "sourcetime")
        raw_datatitle = _xml_text(item, "datatitle")
        raw_datadesc = _xml_text(item, "datadesc")
        datatitle = _clean_record_non_text_xml(item_type, raw_datatitle)
        datadesc = _clean_record_non_text_xml(item_type, raw_datadesc)
        content = datadesc or datatitle

        nested_data: dict[str, Any] | None = None
        nested_note = ""
        if item_type == "chat_history":
            if depth >= max_depth:
                nested_note = "嵌套聊天记录超出层级上限"
            else:
                nested_xml = _xml_text(item, "recordxml")
                nested_root: ET.Element | None = None
                if nested_xml:
                    parsed_n = safe_parse_xml(nested_xml)
                    if parsed_n is None:
                        parsed_n = safe_parse_xml(html.unescape(nested_xml))
                    if parsed_n is not None:
                        nested_root = parsed_n.find("recordinfo") if parsed_n.tag != "recordinfo" else parsed_n
                if nested_root is None:
                    rxml_child = item.find("recordxml/recordinfo")
                    nested_root = rxml_child if rxml_child is not None else item.find("recordinfo")
                if nested_root is not None:
                    nested_data = _parse_chat_history_record(nested_root, depth=depth + 1, max_depth=max_depth)
                    if not content:
                        content = f"[聊天记录] {nested_data['title']}".strip()
                elif has_nested_xml:
                    nested_note = "嵌套聊天记录暂不可用"

        if item_type == "card" and not content:
            for cpath in ("datadesc/msg", "datatitle/msg", "msg"):
                cnode = item.find(cpath)
                if cnode is not None:
                    cnick = (
                        cnode.attrib.get("nickname")
                        or cnode.attrib.get("nick_name")
                        or cnode.attrib.get("alias")
                        or cnode.attrib.get("username")
                        or ""
                    ).strip()
                    if cnick:
                        content = f"[名片] {cnick}"
                        break

        if item_type == "location" and not content:
            loc_node = item.find("location")
            if loc_node is not None:
                poi = (loc_node.attrib.get("poiname") or loc_node.attrib.get("poi") or "").strip()
                lbl = (loc_node.attrib.get("label") or "").strip()
                content = " ".join(p for p in (poi, lbl) if p)

        ch_author = ""
        ch_desc = ""
        ch_cover = ""
        if item_type in ("video_channel", "channels_live"):
            ch_author = _xml_text(item, "finderFeed/nickname") or _xml_text(item, "finderLive/nickname")
            ch_desc = _xml_text(item, "finderFeed/desc") or _xml_text(item, "finderLive/desc")
            ch_cover = (
                _xml_text(item, "finderFeed/mediaList/media/thumbUrl")
                or _xml_text(item, "finderFeed/mediaList/media/coverUrl")
                or _xml_text(item, "finderLive/media/coverUrl")
            ).strip()
            if not content and (ch_desc or ch_author):
                content = f"[视频号] {ch_desc or ch_author}"

        if not content and item_type != "text":
            content = _RECORD_TYPE_LABELS_ZH.get(item_type, f"[{item_type}]")

        entry: dict[str, Any] = {
            "sender": sender,
            "time": time_str,
            "type": item_type,
            "content": content,
        }
        data_id = (item.attrib.get("dataid") or "").strip()
        if _is_clean_token(data_id, max_len=128):
            entry["data_id"] = data_id
        sender_id = (_xml_text(item, "dataitemsource/fromusr") or _xml_text(item, "fromusr")).strip()
        if _is_clean_token(sender_id, max_len=128):
            entry["sender_id"] = sender_id
        src_ts = _safe_int(
            _xml_text(item, "srcMsgCreateTime") or _xml_text(item, "dataitemsource/createtime"),
            0,
        )
        if 946_684_800 <= src_ts < 4_102_444_800:
            entry["timestamp"] = src_ts
        avatar_url = (_xml_text(item, "sourceheadurl") or _xml_text(item, "dataitemsource/headurl")).strip()
        if avatar_url.startswith(("http://", "https://")) and _is_clean_token(avatar_url, max_len=2048):
            entry["avatar_url"] = avatar_url
        from_svr_id = (_xml_text(item, "fromnewmsgid") or _xml_text(item, "dataitemsource/msgid")).strip()
        if _is_clean_token(from_svr_id, max_len=64):
            entry["from_svr_id"] = from_svr_id

        clean_title = datatitle or _xml_text(item, "weburlitem/title")
        if clean_title and item_type not in ("text", "chat_history"):
            entry["title"] = clean_title
        file_ext = (_xml_text(item, "datafmt") or _xml_text(item, "filetype")).strip().lstrip(".")
        if _is_clean_token(file_ext, max_len=32):
            entry["ext"] = file_ext
        full_md5 = (
            _xml_text(item, "fullmd5")
            or _xml_text(item, "md5")
            or _xml_text(item, "emoticonmd5")
            or _xml_text(item, "head256md5")
        ).strip().lower()
        if _is_clean_token(full_md5, max_len=64):
            entry["md5"] = full_md5
        thumb_md5 = (
            _xml_text(item, "thumbfullmd5") or _xml_text(item, "thumbhead256md5")
        ).strip().lower()
        if _is_clean_token(thumb_md5, max_len=64):
            entry["thumb_md5"] = thumb_md5
        src_path = _xml_text(item, "datasrcpath").strip()
        if src_path:
            entry["source_path"] = src_path
        t_path = _xml_text(item, "thumbsourcepath").strip()
        if t_path:
            entry["thumb_path"] = t_path

        link_url = (
            _xml_text(item, "link")
            or _xml_text(item, "streamweburl")
            or _xml_text(item, "weburlitem/link")
            or _xml_text(item, "weburlitem/clean_url")
        ).strip()
        if link_url.startswith(("http://", "https://")):
            entry["url"] = link_url
        if ch_author:
            entry["channels_author"] = ch_author
        if ch_desc:
            entry["channels_desc"] = ch_desc
        if ch_cover.startswith(("http://", "https://")) and _is_clean_token(ch_cover, max_len=2048):
            entry["cover_url"] = ch_cover
        if item_type == "sticker":
            st_url = (_xml_text(item, "cdnurl") or _xml_text(item, "externurl") or _xml_text(item, "thumburl")).strip()
            if st_url.startswith(("http://", "https://")) and _is_clean_token(st_url, max_len=2048):
                entry["sticker_url"] = st_url

        data_size = _safe_int(_xml_text(item, "datasize") or _xml_text(item, "fullsize"), 0)
        if data_size > 0:
            entry["size"] = data_size
        dur = _safe_int(
            _xml_text(item, "duration") or _xml_text(item, "finderFeed/mediaList/media/videoPlayLen"),
            0,
        )
        if dur > 0:
            entry["duration_sec"] = dur
        if nested_data and nested_data.get("items"):
            entry["nested_title"] = nested_data.get("title") or datatitle or "聊天记录"
            entry["nested_items"] = nested_data["items"]
        elif item_type == "chat_history":
            entry["nested_title"] = (nested_data or {}).get("title") or datatitle or "聊天记录"
            if nested_note:
                entry["nested_note"] = nested_note
        items.append(entry)

    return {"title": title, "desc": desc, "items": items}


def _parse_chat_history(appmsg: ET.Element) -> dict[str, Any]:
    title = _xml_text(appmsg, "title")
    desc = _xml_text(appmsg, "des")

    recorditem_raw = _xml_text(appmsg, "recorditem")
    record_root: ET.Element | None = None
    if recorditem_raw:
        parsed = safe_parse_xml(recorditem_raw)
        if parsed is None:
            parsed = safe_parse_xml(html.unescape(recorditem_raw))
        if parsed is not None:
            record_root = parsed.find("recordinfo") if parsed.tag != "recordinfo" else parsed
    else:
        record_root = appmsg.find("recordinfo")

    parsed_rec = _parse_chat_history_record(record_root, depth=0)
    return {
        "title": title or parsed_rec["title"],
        "desc": desc or parsed_rec["desc"],
        "items": parsed_rec["items"],
    }


def _parse_favorite_note(appmsg: ET.Element) -> dict[str, Any]:
    """Extract clean title, plain-text excerpt, and attachment count from `49/24` WeChat Favorite Notes."""
    title = _xml_text(appmsg, "title")
    des = _xml_text(appmsg, "des")
    recorditem_raw = _xml_text(appmsg, "recorditem")
    paragraphs: list[str] = []
    media_count = 0

    if recorditem_raw:
        rec_root = safe_parse_xml(html.unescape(recorditem_raw))
        if rec_root is not None:
            for item in rec_root.findall(".//datalist/dataitem"):
                dt = item.attrib.get("datatype", "1")
                if dt == "1":
                    raw_desc = _xml_text(item, "datadesc")
                    if raw_desc:
                        clean_p = html.unescape(_HTML_TAG_RE.sub("", raw_desc)).strip()
                        if clean_p:
                            paragraphs.append(clean_p)
                else:
                    media_count += 1

    body_text = "\n".join(paragraphs).strip()
    if not body_text and des:
        body_text = html.unescape(_HTML_TAG_RE.sub("", des)).strip()
    clean_title = html.unescape(_HTML_TAG_RE.sub("", title)).strip()
    if not clean_title and body_text:
        clean_title = body_text.splitlines()[0][:60]
    return {
        "kind": "favorite_note",
        "title": clean_title or "收藏笔记",
        "excerpt": body_text[:600],
        "media_count": media_count,
    }


def _parse_group_note(appmsg: ET.Element) -> dict[str, Any]:
    """Parse `49/53` WeChat Group Solitaire (群接龙) into title and numbered entries."""
    title = _xml_text(appmsg, "title")
    des = _xml_text(appmsg, "des")
    sol_info = _xml_text(appmsg, "solitaire_info")
    raw_blob = "\n".join(p for p in (title, des) if p and p != title).strip() or title or des
    if sol_info and not raw_blob:
        sol_root = safe_parse_xml(html.unescape(sol_info))
        if sol_root is not None:
            raw_blob = _xml_text(sol_root, "solitaire_head")

    lines = [ln.strip() for ln in raw_blob.splitlines() if ln.strip()]
    header = ""
    entries: list[str] = []
    entry_re = re.compile(r"^\d+[\.、\s]\s*.+$")
    for ln in lines:
        if entry_re.match(ln):
            entries.append(ln)
        elif not entries:
            cleaned_hdr = ln.lstrip("#").strip()
            if cleaned_hdr in ("接龙", "群接龙") or cleaned_hdr.lower() == "group note":
                continue
            header = f"{header} {cleaned_hdr}".strip() if header else cleaned_hdr
        else:
            entries.append(ln)

    return {
        "kind": "group_note",
        "title": header or "群接龙",
        "entries": entries,
        "raw": raw_blob,
    }


def _parse_group_announcement(appmsg: ET.Element) -> dict[str, Any]:
    """Parse `49/87` WeChat Group Announcement (群公告) XML."""
    ann = (
        _xml_text(appmsg, "textannouncement")
        or _xml_text(appmsg, "announcement")
        or ""
    )
    if not ann:
        rec_raw = _xml_text(appmsg, "recorditem")
        if rec_raw:
            rec_root = safe_parse_xml(html.unescape(rec_raw))
            if rec_root is not None:
                parts = [
                    html.unescape(_HTML_TAG_RE.sub("", _xml_text(it, "datadesc"))).strip()
                    for it in rec_root.findall(".//datalist/dataitem")
                ]
                ann = "\n".join(p for p in parts if p)
    if not ann:
        ann = _xml_text(appmsg, "des") or _xml_text(appmsg, "title")
    ann = re.sub(r"^\s*群公告\s*\n?", "", ann).strip()
    return {
        "kind": "group_announcement",
        "text": ann,
    }


def _extract_oa_articles(root: ET.Element | None, appmsg: ET.Element | None) -> list[dict[str, str]]:
    """Extract multi-article Official Account push items from `<mmreader><category><item>`."""
    articles: list[dict[str, str]] = []
    for container in (appmsg, root):
        if container is None:
            continue
        cat = container.find(".//mmreader/category")
        if cat is None and container.tag == "mmreader":
            cat = container.find("category")
        if cat is None:
            continue
        for item in cat.findall("item"):
            it_title = _xml_text(item, "title")
            it_url = _xml_text(item, "url")
            it_digest = _xml_text(item, "digest") or _xml_text(item, "summary")
            it_cover = _xml_text(item, "cover") or _xml_text(item, "cover_235_1") or _xml_text(item, "cover_1_1")
            if it_title or it_url:
                articles.append(
                    {
                        "title": it_title,
                        "digest": it_digest,
                        "url": it_url,
                        "cover": it_cover,
                    }
                )
        if articles:
            break
    return articles


def _extract_template_notification(root: ET.Element | None, appmsg: ET.Element | None) -> dict[str, Any] | None:
    """Extract structured key-value lines from WeChat Service / Payment `<mmreader><template_detail>` XML."""
    for container in (appmsg, root):
        if container is None:
            continue
        detail = container.find(".//mmreader/template_detail")
        header = container.find(".//mmreader/template_header")
        if detail is None and header is None:
            continue
        header_title = _xml_text(header, "title") if header is not None else ""
        fields: list[dict[str, str]] = []
        if detail is not None:
            top_k = _xml_text(detail, "line_content/topline/key/word")
            top_v = _xml_text(detail, "line_content/topline/value/word")
            if top_k or top_v:
                fields.append({"key": top_k, "value": top_v})
            for line in detail.findall(".//line_content/lines/line"):
                k = _xml_text(line, "key/word")
                v = _xml_text(line, "value/word")
                if k or v:
                    fields.append({"key": k, "value": v})
        if fields or header_title:
            return {"header_title": header_title, "fields": fields}
    return None


def _summarize_referred_message(ref_type_num: int, ref_content: str) -> tuple[str, str]:
    """Summarize a `<refermsg>` target (including nested `49/*` AppMsg XML) into `(type_name, summary_text)`."""
    ref_type = _WECHAT_TYPE_NAMES.get(ref_type_num, str(ref_type_num))
    raw = (ref_content or "").strip()
    if ref_type_num == 1:
        return "text", raw
    if not raw.startswith("<"):
        _, stripped = split_group_sender_prefix(raw, is_group=True)
        if not stripped.startswith("<"):
            return ref_type, raw
        raw = stripped

    if ref_type_num == 3:
        return "image", "[图片]"
    if ref_type_num == 34:
        return "voice", "[语音]"
    if ref_type_num in (43, 62):
        return "video", "[视频]"
    if ref_type_num == 47:
        return "sticker", "[动画表情]"

    ref_xml = safe_parse_xml(raw)
    if ref_type_num == 48:
        lnode = ref_xml.find("location") if ref_xml is not None else None
        poi = (lnode.attrib.get("poiname") or lnode.attrib.get("label") or "").strip() if lnode is not None else ""
        return "location", f"[位置] {poi}".strip()
    if ref_type_num in (42, 66, 67):
        nick = (ref_xml.attrib.get("nickname") or "").strip() if ref_xml is not None else ""
        return "card", f"[名片] {nick}".strip()

    if ref_type_num == 49 and ref_xml is not None:
        inner_app = ref_xml.find("appmsg")
        if inner_app is None and ref_xml.tag == "appmsg":
            inner_app = ref_xml
        if inner_app is not None:
            sub = _safe_int(_xml_text(inner_app, "type"), 0)
            t = _xml_text(inner_app, "title")
            d = _xml_text(inner_app, "des")
            if sub == 57:
                return "text", t or "[引用]"
            if sub in (6, 130):
                return "file", f"[文件] {t}".strip()
            if sub == 8:
                return "sticker", "[动画表情]"
            if sub in (19, 40):
                return "chat_history", f"[聊天记录] {t}".strip()
            if sub == 51:
                feed = inner_app.find("finderFeed")
                author = _xml_text(feed, "nickname")
                fdesc = _xml_text(feed, "desc") or t
                detail = f"{author}：{fdesc}" if (author and fdesc) else (fdesc or author)
                return "channels", f"[视频号] {detail}".strip()
            if sub == 63:
                live = inner_app.find("finderLive")
                host = _xml_text(live, "nickname")
                ldesc = _xml_text(live, "desc") or t
                detail = f"{host}：{ldesc}" if (host and ldesc) else (ldesc or host)
                return "channels_live", f"[视频号直播] {detail}".strip()
            if sub in (33, 36):
                return "miniprogram", f"[小程序] {t}".strip()
            if sub == 24:
                return "note", f"[收藏笔记] {t or d}".strip()
            if sub == 53:
                return "group_note", f"[群接龙] {t.splitlines()[0] if t else ''}".strip()
            if sub == 87:
                return "group_announcement", f"[群公告] {(d or t).splitlines()[0] if (d or t) else ''}".strip()
            if sub == 2000:
                fee = _xml_text(inner_app, "wcpayinfo/feedesc")
                return "transfer", f"[转账] {fee}".strip()
            if sub == 2001:
                rpt = _xml_text(inner_app, "wcpayinfo/sendertitle") or t
                return "red_packet", f"[红包] {rpt}".strip()
            if sub in (3, 76, 92):
                return "music", f"[音乐] {t}".strip()
            return "link", f"[链接] {t}".strip() if t else "[链接]"

    return ref_type, f"[{ref_type}]"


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

    if text.startswith("<sysmsg"):
        root = safe_parse_xml(text)
        if root is None or root.tag != "sysmsg":
            return None
        stype = (root.attrib.get("type") or "").strip()
        if stype != "sysmsgtemplate":
            # Non-displayable internal control message (e.g. functionmsg, dynacfg, delchatroommember, paymsg)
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
    call: dict[str, Any] | None = None,
    channels: dict[str, Any] | None = None,
    note: dict[str, Any] | None = None,
    transcript: dict[str, str] | None = None,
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
    if call is not None:
        out["call"] = call
    if channels is not None:
        out["channels"] = channels
    if note is not None:
        out["note"] = note
    if transcript is not None:
        out["transcript"] = transcript
    return out


def parse_wcdb_message(
    row: dict[str, Any],
    thread_id: str,
    *,
    self_wxid: str = "",
    sender_name_resolver: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Parse a raw WCDB message row into `{"event_type": ..., "data": ..., "media_hints": ...}`."""
    is_group = thread_id.endswith("@chatroom")
    local_id = _safe_int(row.get("local_id", row.get("localId", 0)))
    svr_id_raw = row.get("server_id", row.get("svr_id", row.get("MsgSvrID", "")))
    svr_id = "" if svr_id_raw is None else str(svr_id_raw)
    create_time = _safe_int(row.get("create_time", row.get("CreateTime", 0)))

    raw_type = _safe_int(row.get("local_type", row.get("type", row.get("Type", 0))))
    base_type = raw_type & 0xFFFFFFFF
    encoded_sub_type = (raw_type >> 32) & 0xFFFFFFFF

    # Content & packed info (auto-decompress WCDB Zstd)
    raw_content = row.get("message_content", row.get("content", row.get("StrContent", "")))
    decompressed_content = decompress_wcdb_field(raw_content)
    if isinstance(decompressed_content, bytes):
        content_str = decompressed_content.decode("utf-8", errors="replace")
    else:
        content_str = decompressed_content or ""

    packed_raw = row.get("packed_info_data", row.get("bytes_extra", row.get("BytesExtra")))
    media_hints = extract_media_hints_from_packed_info(packed_raw)

    source_raw = row.get("source", row.get("msgsource", row.get("msg_source", "")))
    if not source_raw and media_hints["msgsource"]:
        source_raw = media_hints["msgsource"]
    mentions = parse_mentions_from_msgsource(source_raw)

    # Determine sender & is_sender
    prefix_sender, body = split_group_sender_prefix(content_str, is_group=is_group)
    row_is_sender = row.get("is_sender", row.get("IsSender"))
    raw_sender_id = str(row.get("sender_id") or "")

    if row_is_sender is not None:
        is_sender = bool(int(row_is_sender))
    elif self_wxid and (raw_sender_id == self_wxid or prefix_sender == self_wxid):
        is_sender = True
    else:
        is_sender = False

    if is_sender:
        sender_id = self_wxid or raw_sender_id or prefix_sender
    elif prefix_sender:
        sender_id = prefix_sender
    elif raw_sender_id:
        sender_id = raw_sender_id
    elif not is_group:
        sender_id = thread_id
    else:
        sender_id = ""

    sender_name = ""
    if sender_id and sender_name_resolver is not None:
        sender_name = sender_name_resolver(sender_id) or ""
    if not sender_name:
        sender_name = str(row.get("sender_name") or sender_id)

    # Type 1: Plain text
    if base_type == 1:
        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="text",
            text=body,
            mentions=mentions,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 3: Image
    if base_type == 3:
        root = safe_parse_xml(body)
        img = root.find("img") if root is not None else None
        attrib = img.attrib if img is not None else {}
        md5 = attrib.get("md5", "") or media_hints["md5"]
        size = _safe_int(attrib.get("hdlength") or attrib.get("length"), 0)
        width = _safe_int(attrib.get("cdnthumbwidth"), 0)
        height = _safe_int(attrib.get("cdnthumbheight"), 0)
        if md5 and not media_hints["md5"]:
            media_hints["md5"] = md5
        media = {
            "available": False,
            "has_thumb": False,
            "filename": f"{md5 or local_id}.jpg",
            "mime": "image/jpeg",
            "size": size,
            "duration_sec": 0.0,
            "width": width,
            "height": height,
            "md5": md5,
        }
        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="image",
            mentions=mentions,
            media=media,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 34: Voice (SILK)
    if base_type == 34:
        root = safe_parse_xml(body)
        vnode = root.find("voicemsg") if root is not None else None
        attrib = vnode.attrib if vnode is not None else {}
        voice_ms = _safe_int(attrib.get("voicelength"), 0)
        size = _safe_int(attrib.get("length"), 0)
        if attrib.get("cancel", "0") == "1":
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="voice",
                mentions=mentions,
            )
            return {"event_type": "message.ignored", "data": payload, "media_hints": media_hints}
        media = {
            "available": False,
            "has_thumb": False,
            "filename": f"voice_{svr_id or local_id}.silk",
            "mime": "audio/silk",
            "size": size,
            "duration_sec": round(voice_ms / 1000.0, 2),
            "width": 0,
            "height": 0,
            "md5": media_hints["md5"],
        }
        tr = extract_voice_transcript(packed_raw)
        final_tr = tr if (tr and tr.get("status") in ("done", "failed")) else None
        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="voice",
            mentions=mentions,
            media=media,
            transcript=final_tr,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 37: Friend verification request (<msg fromusername=... ticket=... opcode="2"/>)
    if base_type == 37:
        if not is_sender:
            fr = parse_friend_request_xml(
                body,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
            )
            if fr is not None:
                return {"event_type": "friend_request.created", "data": fr, "media_hints": media_hints}
        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="friend_request",
            mentions=mentions,
        )
        return {"event_type": "message.ignored", "data": payload, "media_hints": media_hints}

    # Type 42 / 66 / 67: Contact / Official Account / WeCom OpenIM / Customer Service Card
    if base_type in (42, 66, 67):
        root = safe_parse_xml(body)
        attrib = root.attrib if root is not None else {}
        card_wxid = attrib.get("username") or _xml_text(root, "username")
        certflag = _safe_int(attrib.get("certflag"), 0)
        is_wecom = base_type == 66 or card_wxid.endswith("@openim")
        is_kefu = base_type == 67 or card_wxid.endswith("@kf")
        is_official = (not is_wecom and not is_kefu) and (card_wxid.startswith("gh_") or certflag > 0)
        card_kind = "wecom" if is_wecom else ("kefu" if is_kefu else ("official" if is_official else "personal"))

        region = _format_region(
            attrib.get("country", ""),
            attrib.get("province", ""),
            attrib.get("city", ""),
        )
        signature = (attrib.get("sign") or _xml_text(root, "sign")).strip()
        cert_info = (attrib.get("certinfo") or _xml_text(root, "certinfo")).strip()
        organization = (
            attrib.get("openimdesc")
            or _xml_text(root, "openimcard/openimdesc")
            or _xml_text(root, "openimdesc")
        ).strip()

        card: dict[str, Any] = {
            "wxid": card_wxid,
            "alias": attrib.get("alias", ""),
            "nickname": attrib.get("nickname") or _xml_text(root, "nickname"),
            "avatar_url": attrib.get("bigheadimgurl") or attrib.get("smallheadimgurl", ""),
            "is_official": is_official,
            "card_kind": card_kind,
        }
        if region:
            card["region"] = region
        if signature:
            card["signature"] = signature
        if cert_info:
            card["cert_info"] = cert_info
        if organization:
            card["organization"] = organization

        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="card",
            text=card["nickname"] or card["wxid"],
            mentions=mentions,
            card=card,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 43 / 62: Video & Short Video
    if base_type in (43, 62):
        root = safe_parse_xml(body)
        vnode = root.find("videomsg") if root is not None else None
        attrib = vnode.attrib if vnode is not None else {}
        md5 = attrib.get("md5", "") or attrib.get("rawmd5", "") or media_hints["md5"]
        if md5 and not media_hints["md5"]:
            media_hints["md5"] = md5
        media = {
            "available": False,
            "has_thumb": False,
            "filename": f"{md5 or local_id}.mp4",
            "mime": "video/mp4",
            "size": _safe_int(attrib.get("rawlength") or attrib.get("length"), 0),
            "duration_sec": float(_safe_int(attrib.get("playlength"), 0)),
            "width": _safe_int(attrib.get("cdnthumbwidth"), 0),
            "height": _safe_int(attrib.get("cdnthumbheight"), 0),
            "md5": md5,
        }
        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="video",
            mentions=mentions,
            media=media,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 47: Sticker / Custom Emoji
    if base_type == 47:
        root = safe_parse_xml(body)
        enode = root.find("emoji") if root is not None else None
        if enode is None and root is not None and root.tag == "emoji":
            enode = root
        attrib = enode.attrib if enode is not None else {}
        md5 = (attrib.get("md5", "") or media_hints["md5"]).lower()
        if md5 and not media_hints["md5"]:
            media_hints["md5"] = md5
        cdn_url = html.unescape(attrib.get("cdnurl") or attrib.get("thumburl") or "").strip()
        if cdn_url:
            media_hints["cdn_url"] = cdn_url
        if attrib.get("encrypturl"):
            media_hints["encrypt_url"] = html.unescape(attrib["encrypturl"]).strip()
        if attrib.get("aeskey"):
            media_hints["aes_key"] = attrib["aeskey"].strip()
        media = {
            "available": False,
            "has_thumb": False,
            "filename": f"{md5 or local_id}.gif",
            "mime": "image/gif",
            "size": _safe_int(attrib.get("len"), 0),
            "duration_sec": 0.0,
            "width": _safe_int(attrib.get("width"), 0),
            "height": _safe_int(attrib.get("height"), 0),
            "md5": md5,
        }
        if cdn_url.startswith(("http://", "https://")):
            media["cdn_url"] = cdn_url
        if attrib.get("encrypturl"):
            media["encrypt_url"] = html.unescape(attrib["encrypturl"]).strip()
        if attrib.get("aeskey"):
            media["aes_key"] = attrib["aeskey"].strip()
        if attrib.get("productid"):
            media["product_id"] = attrib["productid"]
        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="sticker",
            mentions=mentions,
            media=media,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 48: Location
    if base_type == 48:
        root = safe_parse_xml(body)
        lnode = root.find("location") if root is not None else None
        attrib = lnode.attrib if lnode is not None else {}
        loc = {
            "lat": _safe_float(attrib.get("x"), 0.0),
            "lng": _safe_float(attrib.get("y"), 0.0),
            "scale": _safe_int(attrib.get("scale"), 15),
            "label": attrib.get("label", ""),
            "poi_name": attrib.get("poiname", ""),
        }
        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="location",
            text=loc["poi_name"] or loc["label"],
            mentions=mentions,
            location=loc,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 50: 1-on-1 VoIP Voice / Video Call Record
    if base_type == 50:
        pb_voip_strings = (
            extract_protobuf_strings(decompressed_content)
            if isinstance(decompressed_content, bytes)
            else []
        )
        call_info = _parse_voip_call_record(
            body,
            [*pb_voip_strings, *(media_hints.get("strings") or [])],
        )
        label = "视频通话" if call_info["media"] == "video" else "语音通话"
        text = f"[{label}] {call_info['text']}".strip()
        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="call",
            text=text,
            mentions=mentions,
            call=call_info,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 49: AppMsg (file / sticker / chat_history / quote / channels / notes / link / pay)
    if base_type == 49:
        root = safe_parse_xml(body)
        appmsg = root.find("appmsg") if root is not None else None
        if appmsg is None and root is not None and root.tag == "appmsg":
            appmsg = root

        sub_type = _safe_int(_xml_text(appmsg, "type"), encoded_sub_type)
        title = _xml_text(appmsg, "title")
        des = _xml_text(appmsg, "des")

        # 49/74 & 49/131: File upload in-progress placeholder (mutates to 49/6 or 49/130 once complete)
        if sub_type in (74, 131):
            media_hints["upload_pending"] = True
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="file_pending",
                text=title,
                mentions=mentions,
            )
            return {"event_type": "message.ignored", "data": payload, "media_hints": media_hints}

        # 49/6 & 49/130: File attachment
        if sub_type in (6, 130):
            attach = appmsg.find("appattach") if appmsg is not None else None
            ext = _xml_text(attach, "fileext").lstrip(".")
            filename = title or (f"file_{local_id}.{ext}" if ext else f"file_{local_id}")
            if ext and "." not in filename:
                filename = f"{filename}.{ext}"
            guessed_mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            md5 = (_xml_text(appmsg, "md5") or _xml_text(attach, "md5") or media_hints["md5"]).lower()
            if md5 and not media_hints["md5"]:
                media_hints["md5"] = md5
            media_hints["filename"] = filename
            media = {
                "available": False,
                "has_thumb": False,
                "filename": filename,
                "mime": guessed_mime,
                "size": _safe_int(_xml_text(attach, "totallen"), 0),
                "duration_sec": 0.0,
                "width": 0,
                "height": 0,
                "md5": md5,
            }
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="file",
                text=filename,
                mentions=mentions,
                media=media,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/8: Shared App Sticker / Custom Emoji
        if sub_type == 8:
            attach = appmsg.find("appattach") if appmsg is not None else None
            md5 = (
                _xml_text(attach, "emoticonmd5")
                or _xml_text(appmsg, "md5")
                or media_hints["md5"]
            ).lower()
            if md5 and not media_hints["md5"]:
                media_hints["md5"] = md5
            cdn_url = html.unescape(_xml_text(appmsg, "thumburl") or _xml_text(attach, "cdnthumburl")).strip()
            if cdn_url:
                media_hints["cdn_url"] = cdn_url
            media = {
                "available": False,
                "has_thumb": False,
                "filename": f"{md5 or local_id}.gif",
                "mime": "image/gif",
                "size": _safe_int(_xml_text(attach, "totallen"), 0),
                "duration_sec": 0.0,
                "width": 0,
                "height": 0,
                "md5": md5,
            }
            if cdn_url.startswith(("http://", "https://")):
                media["cdn_url"] = cdn_url
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="sticker",
                mentions=mentions,
                media=media,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/17: Real-time Location Sharing
        if sub_type == 17:
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="location_sharing",
                text=title or des or "发起了实时位置共享",
                mentions=mentions,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/19 or 49/40: Combined Chat History (including nested multi-level histories)
        if sub_type in (19, 40) and appmsg is not None:
            history = _parse_chat_history(appmsg)
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="chat_history",
                text=history["title"] or title,
                mentions=mentions,
                chat_history=history,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/24: WeChat Favorite Note (收藏笔记)
        if sub_type == 24 and appmsg is not None:
            fav_note = _parse_favorite_note(appmsg)
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="note",
                text=fav_note["title"],
                mentions=mentions,
                note=fav_note,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/50: WeChat Video Channels Profile Card (<finderNameCard>)
        if sub_type == 50 and appmsg is not None:
            fc = appmsg.find("finderNameCard")
            fc_nick = _xml_text(fc, "nickname") or title
            fc_user = _xml_text(fc, "username")
            fc_job = _xml_text(fc, "auth_job") or _xml_text(fc, "authJob") or des
            fc_avatar = _xml_text(fc, "headUrl") or _xml_text(fc, "avatar")
            card = {
                "wxid": fc_user,
                "alias": "",
                "nickname": fc_nick,
                "avatar_url": fc_avatar,
                "is_official": True,
                "card_kind": "channels",
            }
            if fc_job:
                card["cert_info"] = fc_job
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="card",
                text=fc_nick or "视频号名片",
                mentions=mentions,
                card=card,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/51: WeChat Video Channels Post (<finderFeed>)
        if sub_type == 51 and appmsg is not None:
            feed = appmsg.find("finderFeed")
            author = _xml_text(feed, "nickname")
            fdesc = _xml_text(feed, "desc") or title or des
            obj_id = _xml_text(feed, "objectId")
            avatar = _xml_text(feed, "avatar") or _xml_text(feed, "headUrl")
            media_nodes = feed.findall(".//mediaList/media") if feed is not None else []
            media_items: list[dict[str, Any]] = []
            for idx, mnode in enumerate(media_nodes):
                m_type_num = _safe_int(_xml_text(mnode, "mediaType"), 0)
                m_url = _xml_text(mnode, "url")
                m_url_tok = _xml_text(mnode, "urlToken")
                m_thumb = _xml_text(mnode, "thumbUrl") or _xml_text(mnode, "coverUrl")
                m_thumb_tok = _xml_text(mnode, "thumbUrlToken") or _xml_text(mnode, "coverUrlToken")
                m_decode_key = _xml_text(mnode, "decodeKey")
                m_dur = _safe_float(
                    _xml_text(mnode, "videoPlayLen") or _xml_text(mnode, "videoPlayDuration"),
                    0.0,
                )
                m_width = _safe_int(_xml_text(mnode, "width"), 0)
                m_height = _safe_int(_xml_text(mnode, "height"), 0)
                m_size = _safe_int(_xml_text(mnode, "fileSize"), 0)
                if m_type_num == 4 or (m_type_num == 0 and (m_dur > 0 or "video" in m_url.lower())):
                    m_kind = "video"
                else:
                    m_kind = "image"
                if m_url or m_thumb:
                    media_items.append(
                        {
                            "index": idx,
                            "kind": m_kind,
                            "url": m_url,
                            "url_token": m_url_tok,
                            "thumb_url": m_thumb,
                            "thumb_token": m_thumb_tok,
                            "decode_key": m_decode_key,
                            "duration_sec": m_dur,
                            "width": m_width,
                            "height": m_height,
                            "size": m_size,
                        }
                    )

            first_item = media_items[0] if media_items else {}
            thumb_url = str(first_item.get("thumb_url") or _xml_text(appmsg, "thumburl") or "")
            video_item = next((it for it in media_items if it["kind"] == "video"), None)
            video_url = str((video_item or first_item).get("url") or "")
            decode_key = str((video_item or first_item).get("decode_key") or "")
            duration_sec = float((video_item or first_item).get("duration_sec") or 0.0)
            if video_item is not None:
                media_kind = "video"
            elif len(media_items) >= 2:
                media_kind = "album"
            elif len(media_items) == 1:
                media_kind = "image"
            else:
                media_kind = "card"

            channels_info = {
                "object_id": obj_id,
                "author": author,
                "title": fdesc,
                "thumb_url": thumb_url,
                "video_url": video_url,
                "decode_key": decode_key,
                "duration_sec": duration_sec,
                "avatar": avatar,
                "media_kind": media_kind,
                "media_items": media_items,
            }
            summary_txt = f"[视频号] {author}：{fdesc}".strip(" ：") if (author or fdesc) else "[视频号]"
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="channels",
                text=summary_txt,
                mentions=mentions,
                channels=channels_info,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/53: Group Solitaire / Group Note (群接龙)
        if sub_type == 53 and appmsg is not None:
            gnote = _parse_group_note(appmsg)
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="group_note",
                text=gnote["raw"] or gnote["title"],
                mentions=mentions,
                note=gnote,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/57: Quote / Reply message (with recursive AppMsg summary & partial substring quote)
        if sub_type == 57:
            refer = appmsg.find("refermsg") if appmsg is not None else None
            ref_type_num = _safe_int(_xml_text(refer, "type"), 1)
            ref_raw_content = _xml_text(refer, "content")
            ref_type, ref_summary = _summarize_referred_message(ref_type_num, ref_raw_content)
            partial_text = _xml_text(refer, "partialtext/text") or _xml_text(refer, "partialtext")
            quote: dict[str, Any] = {
                "svr_id": _xml_text(refer, "svrid"),
                "sender_name": _xml_text(refer, "displayname"),
                "type": ref_type,
                "text": ref_summary,
            }
            if partial_text:
                quote["partial_text"] = partial_text
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="text",
                text=title,
                quote=quote,
                mentions=mentions,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/62: AppMsg Pat (<patMsg>)
        if sub_type == 62 and appmsg is not None:
            rec = appmsg.find(".//patMsg/records/record")
            tmpl = _xml_text(rec, "templete") or _xml_text(rec, "template") or title or des
            pat_text = _format_pat_template(tmpl, sender_name_resolver)
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="pat",
                text=pat_text,
                mentions=mentions,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/63: WeChat Video Channels Live (<finderLive>)
        if sub_type == 63 and appmsg is not None:
            live = appmsg.find("finderLive")
            host = _xml_text(live, "nickname")
            ldesc = _xml_text(live, "desc") or title or des
            status_num = _safe_int(_xml_text(live, "liveStatus"), 1)
            live_status = "live" if status_num == 1 else "ended"
            cover_url = _xml_text(live, "coverUrl") or _xml_text(live, "headUrl") or _xml_text(appmsg, "thumburl")
            channels_live = {
                "host": host,
                "title": ldesc,
                "live_status": live_status,
                "thumb_url": cover_url,
            }
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="channels_live",
                text=f"[视频号直播] {host}：{ldesc}".strip(" ："),
                mentions=mentions,
                channels=channels_live,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/87: Group Announcement (群公告)
        if sub_type == 87 and appmsg is not None:
            gann = _parse_group_announcement(appmsg)
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="group_announcement",
                text=gann["text"],
                mentions=mentions,
                note=gann,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/2000: Transfer
        if sub_type == 2000:
            pay = appmsg.find("wcpayinfo") if appmsg is not None else None
            paysubtype = _safe_int(_xml_text(pay, "paysubtype"), 1)
            feedesc = _xml_text(pay, "feedesc")
            memo = _xml_text(pay, "pay_memo")
            transfer_id = _xml_text(pay, "transferid") or _xml_text(pay, "transcationid")
            if paysubtype == 3:
                prefix_label = "[转账已收款]"
                pay_status = "accepted"
            elif paysubtype == 4:
                prefix_label = "[转账已退还]"
                pay_status = "rejected"
            else:
                prefix_label = "[转账]"
                pay_status = "pending"
            parts = [p for p in (feedesc, memo) if p]
            text = f"{prefix_label} {' - '.join(parts)}" if parts else f"{prefix_label} {des or title}".strip()
            payment = {
                "kind": "transfer",
                "paysubtype": paysubtype,
                "status": pay_status,
                "feedesc": feedesc,
                "memo": memo,
                "transfer_id": transfer_id,
                "title": title or des,
                "claimable": bool(not is_group and not is_sender and paysubtype in (0, 1)),
            }
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="transfer",
                text=text,
                mentions=mentions,
                payment=payment,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/2001: Red packet
        if sub_type == 2001:
            pay = appmsg.find("wcpayinfo") if appmsg is not None else None
            rp_title = _xml_text(pay, "sendertitle") or _xml_text(pay, "receivertitle") or title or des
            native_url = _xml_text(pay, "nativeurl") or _xml_text(appmsg, "url")
            scene_id = _xml_text(pay, "sceneid")
            text = f"[红包] {rp_title}".strip()
            payment = {
                "kind": "red_packet",
                "paysubtype": 0,
                "feedesc": "",
                "memo": "",
                "transfer_id": "",
                "title": rp_title,
                "native_url": native_url,
                "scene_id": scene_id,
                "claimable": bool(not is_group and not is_sender),
            }
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="red_packet",
                text=text,
                mentions=mentions,
                payment=payment,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/2002 & 49/2003: Group Split Bill (群收款 AA)
        if sub_type in (2002, 2003):
            bill_title = title or des or "群收款"
            payment = {
                "kind": "split_bill",
                "title": bill_title,
                "claimable": False,
            }
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="split_bill",
                text=f"[群收款] {bill_title}".strip(),
                mentions=mentions,
                payment=payment,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # 49/5, 33, 36, 3, 76, or default: OA Multi-Article / Template Notification / Mini Program / Link
        url = _xml_text(appmsg, "url")
        source_name = (
            _xml_text(root, "sourcedisplayname")
            or _xml_text(appmsg, "sourcedisplayname")
            or _xml_text(appmsg, ".//mmreader/publisher/nickname")
            or _xml_text(root, ".//mmreader/publisher/nickname")
        )
        source_wxid = (
            _xml_text(root, "sourceusername")
            or _xml_text(appmsg, "sourceusername")
            or _xml_text(appmsg, ".//mmreader/publisher/username")
            or _xml_text(root, ".//mmreader/publisher/username")
        )
        raw_app_name = _xml_text(root, "appinfo/appname") or _xml_text(appmsg, "appinfo/appname")
        thumb_url = _xml_text(appmsg, "thumburl") or _xml_text(appmsg, "appattach/cdnthumburl")

        # Structured service / payment template notification (<mmreader><template_detail>)
        tmpl_notif = _extract_template_notification(root, appmsg)
        if tmpl_notif is not None and tmpl_notif["fields"]:
            app_name = _infer_link_app_name(url, source_name, raw_app_name, source_wxid)
            notif_title = tmpl_notif["header_title"] or title or "服务通知"
            notif_data = {
                "kind": "template_notification",
                "title": notif_title,
                "source_name": source_name or app_name,
                "fields": tmpl_notif["fields"],
                "url": url,
            }
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="template_notification",
                text=notif_title,
                mentions=mentions,
                note=notif_data,
            )
            return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        # Multi-article Official Account push (<mmreader><category><item>)
        oa_articles = _extract_oa_articles(root, appmsg)
        if oa_articles:
            lead = oa_articles[0]
            url = url or lead["url"]
            title = title or lead["title"]
            des = des or lead["digest"]
            thumb_url = thumb_url or lead["cover"]

        app_name = _infer_link_app_name(url, source_name, raw_app_name, source_wxid)
        link: dict[str, Any] = {
            "url": url,
            "title": title,
            "description": des,
            "source_name": source_name or app_name,
            "source_wxid": source_wxid,
            "thumb_url": thumb_url,
            "app_name": app_name,
        }
        if sub_type > 0:
            link["app_type"] = sub_type
        if len(oa_articles) > 1:
            link["articles"] = oa_articles

        weapp = appmsg.find("weappinfo") if appmsg is not None else None
        if weapp is not None or sub_type in (33, 36):
            mp_appid = _xml_text(weapp, "appid") or _xml_text(appmsg, "appid")
            mp_user = _xml_text(weapp, "username") or source_wxid
            mp_path = _xml_text(weapp, "pagepath")
            mp_icon = _xml_text(weapp, "weappiconurl")
            if not thumb_url and mp_icon:
                link["thumb_url"] = mp_icon
            if mp_appid or mp_user or mp_path:
                link["mini_program"] = {
                    "app_id": mp_appid,
                    "app_username": mp_user,
                    "page_path": mp_path,
                }

        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="link",
            text=title or url,
            mentions=mentions,
            link=link,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 10000 / 10002: System / Revoke / Pat / SysmsgTemplate / Control Envelope Filter
    if base_type in (10000, 10002):
        root = safe_parse_xml(body)
        if root is not None:
            revoke = root.find("revokemsg")
            if revoke is None and root.tag == "revokemsg":
                revoke = root
            if revoke is not None:
                revoked_svr_id = _xml_text(revoke, "newmsgid") or _xml_text(revoke, "msgid") or svr_id
                replace_text = _xml_text(revoke, "replacemsg") or "撤回了一条消息"
                return {
                    "event_type": "message.revoked",
                    "data": {
                        "thread_id": thread_id,
                        "svr_id": revoked_svr_id,
                        "local_id": local_id,
                        "replace_text": replace_text,
                    },
                    "media_hints": media_hints,
                }

            sys_type = root.attrib.get("type", "").lower()
            pat = root.find("pat")
            if sys_type == "pat" or pat is not None:
                template = _xml_text(pat, "template") or _xml_text(root, "template")
                if template:
                    pat_text = _format_pat_template(template, sender_name_resolver)
                else:
                    from_u = _xml_text(pat, "fromusername")
                    patted_u = _xml_text(pat, "pattedusername")
                    from_name = (sender_name_resolver(from_u) if sender_name_resolver else "") or from_u
                    patted_name = (sender_name_resolver(patted_u) if sender_name_resolver else "") or patted_u
                    pat_text = f"{from_name} 拍了拍 {patted_name}".strip()
                payload = _base_payload(
                    thread_id=thread_id,
                    local_id=local_id,
                    svr_id=svr_id,
                    create_time=create_time,
                    is_sender=is_sender,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    msg_type="pat",
                    text=pat_text,
                    mentions=mentions,
                )
                return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

        clean_sys = parse_wx_system_text(body, sender_name_resolver=sender_name_resolver)
        if clean_sys is None:
            payload = _base_payload(
                thread_id=thread_id,
                local_id=local_id,
                svr_id=svr_id,
                create_time=create_time,
                is_sender=is_sender,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="system",
                text="",
                mentions=mentions,
            )
            return {"event_type": "message.ignored", "data": payload, "media_hints": media_hints}

        payload = _base_payload(
            thread_id=thread_id,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type="system",
            text=clean_sys,
            mentions=mentions,
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Unknown fallback
    payload = _base_payload(
        thread_id=thread_id,
        local_id=local_id,
        svr_id=svr_id,
        create_time=create_time,
        is_sender=is_sender,
        sender_id=sender_id,
        sender_name=sender_name,
        msg_type="unknown",
        text=body[:500] if body else "",
        mentions=mentions,
    )
    return {"event_type": "message.created", "data": payload, "media_hints": media_hints}
