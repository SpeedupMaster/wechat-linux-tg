"""WeChat 4.x WCDB message parser (XML + zero-codegen Wire Protobuf).

Parses raw WCDB `Msg_<md5>` rows into the canonical `message.created` and `message.revoked`
event payloads expected by `wechatd` and `tg-bridge`.
"""

from __future__ import annotations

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
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_WECHAT_TYPE_NAMES: dict[int, str] = {
    1: "text",
    3: "image",
    34: "voice",
    42: "card",
    43: "video",
    47: "sticker",
    48: "location",
    49: "link",
    10000: "system",
    10002: "system",
}

_RECORD_DATATYPE_NAMES: dict[str, str] = {
    "1": "text",
    "2": "image",
    "3": "voice",
    "4": "video",
    "5": "link",
    "6": "location",
    "8": "file",
    "17": "chat_history",
    "19": "miniprogram",
    "22": "video_channel",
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
            # Prefer decoding as nested message if it has non-printable structure
            text = _is_printable_utf8(val)
            nested: list[str] = []
            if max_depth > 1 and len(val) >= 2:
                try:
                    parse_protobuf_fields(val)
                    nested = extract_protobuf_strings(val, max_depth=max_depth - 1)
                except ValueError:
                    nested = []
            if nested and (text is None or len(nested) > 1 or any(ch in val for ch in (0x08, 0x0A, 0x12, 0x1A))):
                out.extend(nested)
            elif text is not None:
                out.append(text)
    return out


def safe_parse_xml(xml_text: str) -> ET.Element | None:
    """Safely parse WeChat XML after sanitizing control characters and bare ampersands."""
    if not xml_text:
        return None
    cleaned = _CTRL_CHARS_RE.sub("", xml_text).strip()
    if not cleaned:
        return None
    xml_start = cleaned.find("<")
    if xml_start > 0:
        cleaned = cleaned[xml_start:]
    if not cleaned.startswith("<"):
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
    """Extract local path / filename / md5 / msgsource hints from WCDB `packed_info_data` / `BytesExtra`."""
    hints: dict[str, Any] = {"paths": [], "md5": "", "msgsource": ""}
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
        r"\.(?:dat|jpg|jpeg|png|gif|webp|bmp|mp4|mov|silk|aud|amr|mp3|m4a|pdf|zip|docx?|xlsx?|pptx?|txt|bin)$",
        re.IGNORECASE,
    )
    for s in strings:
        st = s.strip()
        if not st:
            continue
        if "<msgsource" in st:
            hints["msgsource"] = st
        elif md5_re.fullmatch(st) and not hints["md5"]:
            hints["md5"] = st.lower()
        elif ("/" in st or "\\" in st or media_ext_re.search(st)) and not st.startswith("http"):
            if st not in hints["paths"]:
                hints["paths"].append(st)
    return hints


def _infer_link_app_name(url: str, source_name: str, app_name: str, source_wxid: str) -> str:
    host = urlparse(url).netloc.lower() if url else ""
    if "mp.weixin.qq.com" in host or source_wxid.startswith("gh_"):
        return app_name or "微信公众号"
    if any(d in host for d in ("bilibili.com", "b23.tv")):
        return "哔哩哔哩"
    if any(d in host for d in ("douyin.com", "iesdouyin.com")):
        return "抖音"
    if any(d in host for d in ("xiaohongshu.com", "xhslink.com")):
        return "小红书"
    return app_name or source_name or ""


def _parse_chat_history(appmsg: ET.Element) -> dict[str, Any]:
    title = _xml_text(appmsg, "title")
    desc = _xml_text(appmsg, "des")
    items: list[dict[str, str]] = []

    recorditem_raw = _xml_text(appmsg, "recorditem")
    record_root: ET.Element | None = None
    if recorditem_raw:
        unescaped = html.unescape(recorditem_raw)
        record_root = safe_parse_xml(unescaped)
    else:
        record_root = appmsg.find("recordinfo")

    if record_root is not None:
        if not title:
            title = _xml_text(record_root, "title")
        if not desc:
            desc = _xml_text(record_root, "desc")
        for item in record_root.findall(".//datalist/dataitem"):
            datatype = item.attrib.get("datatype", "1")
            item_type = _RECORD_DATATYPE_NAMES.get(datatype, "text")
            sender = _xml_text(item, "sourcename")
            time_str = _xml_text(item, "sourcetime")
            content = _xml_text(item, "datadesc") or _xml_text(item, "datatitle")
            if not content and item_type != "text":
                content = f"[{item_type}]"
            items.append(
                {
                    "sender": sender,
                    "time": time_str,
                    "type": item_type,
                    "content": content,
                }
            )

    return {"title": title, "desc": desc, "items": items}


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
) -> dict[str, Any]:
    return {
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
        )
        return {"event_type": "message.created", "data": payload, "media_hints": media_hints}

    # Type 42: Contact / Official Account Card
    if base_type == 42:
        root = safe_parse_xml(body)
        attrib = root.attrib if root is not None else {}
        card_wxid = attrib.get("username", "")
        certflag = _safe_int(attrib.get("certflag"), 0)
        card = {
            "wxid": card_wxid,
            "alias": attrib.get("alias", ""),
            "nickname": attrib.get("nickname", ""),
            "avatar_url": attrib.get("bigheadimgurl") or attrib.get("smallheadimgurl", ""),
            "is_official": card_wxid.startswith("gh_") or certflag > 0,
        }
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

    # Type 43: Video
    if base_type == 43:
        root = safe_parse_xml(body)
        vnode = root.find("videomsg") if root is not None else None
        attrib = vnode.attrib if vnode is not None else {}
        md5 = attrib.get("md5", "") or media_hints["md5"]
        if md5 and not media_hints["md5"]:
            media_hints["md5"] = md5
        media = {
            "available": False,
            "has_thumb": False,
            "filename": f"{md5 or local_id}.mp4",
            "mime": "video/mp4",
            "size": _safe_int(attrib.get("length"), 0),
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
        attrib = enode.attrib if enode is not None else {}
        md5 = attrib.get("md5", "") or media_hints["md5"]
        if md5 and not media_hints["md5"]:
            media_hints["md5"] = md5
        cdn_url = attrib.get("cdnurl", "")
        if cdn_url:
            media_hints["cdn_url"] = cdn_url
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

    # Type 49: AppMsg (file / chat_history / quote / link / transfer / red_packet)
    if base_type == 49:
        root = safe_parse_xml(body)
        appmsg = root.find("appmsg") if root is not None else None
        if appmsg is None and root is not None and root.tag == "appmsg":
            appmsg = root

        sub_type = _safe_int(_xml_text(appmsg, "type"), encoded_sub_type)
        title = _xml_text(appmsg, "title")
        des = _xml_text(appmsg, "des")

        # 49/6: File attachment
        if sub_type == 6:
            attach = appmsg.find("appattach") if appmsg is not None else None
            ext = _xml_text(attach, "fileext").lstrip(".")
            filename = title or (f"file_{local_id}.{ext}" if ext else f"file_{local_id}")
            if ext and "." not in filename:
                filename = f"{filename}.{ext}"
            guessed_mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            md5 = _xml_text(appmsg, "md5") or _xml_text(attach, "md5") or media_hints["md5"]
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

        # 49/19 or 49/40: Combined Chat History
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

        # 49/57: Quote / Reply message
        if sub_type == 57:
            refer = appmsg.find("refermsg") if appmsg is not None else None
            ref_type_num = _safe_int(_xml_text(refer, "type"), 1)
            ref_type = _WECHAT_TYPE_NAMES.get(ref_type_num, str(ref_type_num))
            ref_content = _xml_text(refer, "content")
            if ref_type_num != 1 and ref_content.startswith("<"):
                ref_content = f"[{ref_type}]"
            quote = {
                "svr_id": _xml_text(refer, "svrid"),
                "sender_name": _xml_text(refer, "displayname"),
                "type": ref_type,
                "text": ref_content,
            }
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

        # 49/2000: Transfer
        if sub_type == 2000:
            pay = appmsg.find("wcpayinfo") if appmsg is not None else None
            paysubtype = _safe_int(_xml_text(pay, "paysubtype"), 1)
            feedesc = _xml_text(pay, "feedesc")
            memo = _xml_text(pay, "pay_memo")
            transfer_id = _xml_text(pay, "transferid") or _xml_text(pay, "transcationid")
            if paysubtype == 3:
                prefix_label = "[转账已收款]"
            elif paysubtype == 4:
                prefix_label = "[转账已退还]"
            else:
                prefix_label = "[转账]"
            parts = [p for p in (feedesc, memo) if p]
            text = f"{prefix_label} {' - '.join(parts)}" if parts else f"{prefix_label} {des or title}".strip()
            payment = {
                "kind": "transfer",
                "paysubtype": paysubtype,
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
            text = f"[红包] {rp_title}".strip()
            payment = {
                "kind": "red_packet",
                "paysubtype": 0,
                "feedesc": "",
                "memo": "",
                "transfer_id": "",
                "title": rp_title,
                "native_url": native_url,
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

        # 49/5, 33, 36, or default: Link / Article / Mini-program / Bilibili / Douyin / XHS
        url = _xml_text(appmsg, "url")
        source_name = _xml_text(root, "sourcedisplayname") or _xml_text(appmsg, "sourcedisplayname")
        source_wxid = _xml_text(root, "sourceusername") or _xml_text(appmsg, "sourceusername")
        raw_app_name = _xml_text(root, "appinfo/appname") or _xml_text(appmsg, "appinfo/appname")
        thumb_url = _xml_text(appmsg, "thumburl") or _xml_text(appmsg, "appattach/cdnthumburl")
        app_name = _infer_link_app_name(url, source_name, raw_app_name, source_wxid)
        link = {
            "url": url,
            "title": title,
            "description": des,
            "source_name": source_name or app_name,
            "source_wxid": source_wxid,
            "thumb_url": thumb_url,
            "app_name": app_name,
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

    # Type 10000 / 10002: System / Revoke / Pat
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

        clean_sys = html.unescape(_HTML_TAG_RE.sub("", body)).strip()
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
