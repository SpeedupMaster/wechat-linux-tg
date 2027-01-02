"""WeChat 4.x AppMsg (`local_type == 49`) parsers (files, quotes, chat history, channels, notes, links, pay)."""

from __future__ import annotations

import html
import mimetypes
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from wechat_box.parser.xml_utils import (
    _HTML_TAG_RE,
    _WECHAT_TYPE_NAMES,
    _base_payload,
    _format_pat_template,
    _is_clean_token,
    _safe_float,
    _safe_int,
    _xml_text,
    safe_parse_xml,
    split_group_sender_prefix,
)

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

_FINDER_UPGRADE_TITLE_HINTS: tuple[str, ...] = (
    "当前微信版本不支持",
    "请升级至最新版本",
    "does not support this content",
    "update to the latest version",
)
_URL_MD5_PARAM_RE = re.compile(r"(?:^|[?&])(?:m|md5)=([0-9a-fA-F]{32})(?:[&#]|$)")


def _is_finder_upgrade_placeholder(text: str) -> bool:
    low = (text or "").strip().lower()
    return bool(low) and any(h in low for h in _FINDER_UPGRADE_TITLE_HINTS)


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


def _unescape_xml_value(raw: str, *, max_rounds: int = 3) -> str:
    cur = (raw or "").strip()
    for _ in range(max_rounds):
        nxt = html.unescape(cur).strip()
        if nxt == cur:
            break
        cur = nxt
    return cur


def _extract_embedded_xml_snippet(blob: str) -> str:
    s = (blob or "").strip()
    if not s:
        return ""
    for cand in (s, _unescape_xml_value(s)):
        if cand.startswith("<") and cand.endswith(">"):
            return cand
        _, stripped = split_group_sender_prefix(cand, is_group=True)
        stripped = stripped.strip()
        if stripped.startswith("<") and stripped.endswith(">"):
            return stripped
    return ""


def _extract_record_item_emoji_meta(item: ET.Element, *raw_blobs: str) -> dict[str, str]:
    """Extract sticker MD5, CDN/extern/encrypt/thumb URLs, and AES key from `<dataitem>` or embedded `<emoji>` XML."""
    containers: list[ET.Element] = [item]
    for tag in ("emojiitem", "emoticonitem", "emoji", "appattach"):
        for cnode in item.findall(f".//{tag}"):
            if cnode not in containers:
                containers.append(cnode)

    for blob in raw_blobs:
        low = (blob or "").lower()
        if not low or ("emoji" not in low and "emoticon" not in low):
            continue
        snippet = _extract_embedded_xml_snippet(blob)
        if not snippet:
            continue
        parsed = safe_parse_xml(snippet)
        if parsed is None:
            continue
        if parsed.tag in ("emoji", "emojiitem", "emoticonitem", "appattach") and parsed not in containers:
            containers.append(parsed)
        for sub_tag in ("emoji", "emojiitem", "emoticonitem", "appattach"):
            for sub in parsed.findall(f".//{sub_tag}"):
                if sub not in containers:
                    containers.append(sub)

    def _pick(*names: str) -> str:
        for name in names:
            for node in containers:
                attr_val = (node.attrib.get(name) or "").strip()
                if attr_val:
                    return _unescape_xml_value(attr_val)
                child_val = _xml_text(node, name).strip()
                if child_val:
                    return _unescape_xml_value(child_val)
        return ""

    return {
        "md5": _pick("emoticonmd5", "md5", "fullmd5", "head256md5").lower(),
        "cdn_url": _pick("cdnurl", "cdn_url"),
        "extern_url": _pick("externurl", "extern_url"),
        "encrypt_url": _pick("encrypturl", "encrypt_url"),
        "thumb_url": _pick("thumburl", "thumb_url"),
        "aes_key": _pick("aeskey", "aes_key", "cdndatakey", "cdnthumbkey"),
        "extern_md5": _pick("externmd5", "extern_md5").lower(),
    }


def _has_embedded_emoji_xml(*raw_blobs: str) -> bool:
    for blob in raw_blobs:
        low = (blob or "").lower()
        if not low or ("emoji" not in low and "emoticon" not in low):
            continue
        unesc = _unescape_xml_value(blob)
        if (
            "<emoji " in unesc
            or "<emoji>" in unesc
            or "<emojiitem" in unesc
            or "<emoticonitem" in unesc
            or "<emoticonmd5>" in unesc
        ):
            return True
    return False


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


def _parse_chat_history_record(
    record_root: ET.Element | None,
    *,
    depth: int = 0,
    max_depth: int = 4,
) -> dict[str, Any]:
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
        raw_datatitle = _xml_text(item, "datatitle")
        raw_datadesc = _xml_text(item, "datadesc")
        if has_nested_xml:
            item_type = "chat_history"
        else:
            item_type = _RECORD_DATATYPE_NAMES.get(datatype, "text")
            if item_type != "sticker" and (
                item.find("emojiitem") is not None
                or item.find("emoticonitem") is not None
                or item.find("emoji") is not None
                or bool(_xml_text(item, "emoticonmd5").strip())
                or (item_type == "text" and _has_embedded_emoji_xml(raw_datadesc, raw_datatitle))
            ):
                item_type = "sticker"
        sender = (
            _xml_text(item, "sourcename")
            or _xml_text(item, "displayname")
            or _xml_text(item, "dataitemsource/sourcename")
            or _xml_text(item, "dataitemsource/displayname")
        )
        time_str = _xml_text(item, "sourcetime")
        datatitle = _clean_record_non_text_xml(item_type, raw_datatitle)
        datadesc = _clean_record_non_text_xml(item_type, raw_datadesc)
        if item_type == "link":
            if not datatitle:
                datatitle = (_xml_text(item, "weburlitem/pagetitle") or _xml_text(item, "weburlitem/title")).strip()
            if not datadesc:
                datadesc = (_xml_text(item, "weburlitem/pagedesc") or _xml_text(item, "weburlitem/desc")).strip()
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
        to_id = (_xml_text(item, "dataitemsource/tousr") or _xml_text(item, "tousr")).strip()
        if _is_clean_token(to_id, max_len=128):
            entry["to_id"] = to_id
        real_chat_id = (
            _xml_text(item, "dataitemsource/realchatname")
            or _xml_text(item, "realchatname")
            or _xml_text(item, "dataitemsource/chatname")
        ).strip()
        if _is_clean_token(real_chat_id, max_len=128):
            entry["real_chat_id"] = real_chat_id
        src_ts = _safe_int(
            _xml_text(item, "srcMsgCreateTime") or _xml_text(item, "dataitemsource/createtime"),
            0,
        )
        if 946_684_800 <= src_ts < 4_102_444_800:
            entry["timestamp"] = src_ts
        avatar_url = (_xml_text(item, "sourceheadurl") or _xml_text(item, "dataitemsource/headurl")).strip()
        if avatar_url.startswith(("http://", "https://")) and _is_clean_token(avatar_url, max_len=2048):
            entry["avatar_url"] = avatar_url
        from_svr_id = (
            _xml_text(item, "fromnewmsgid")
            or _xml_text(item, "dataitemsource/newmsgid")
            or _xml_text(item, "dataitemsource/msgid")
        ).strip()
        if _is_clean_token(from_svr_id, max_len=64):
            entry["from_svr_id"] = from_svr_id

        clean_title = datatitle or _xml_text(item, "weburlitem/pagetitle") or _xml_text(item, "weburlitem/title")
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
        if item_type == "link":
            link_source_name = (
                _xml_text(item, "weburlitem/appmsgshareitem/src_displayname")
                or _xml_text(item, "appmsgshareitem/src_displayname")
                or _xml_text(item, "weburlitem/sourcedisplayname")
                or _xml_text(item, "sourcedisplayname")
                or _xml_text(item, "dataitemsource/sourcedisplayname")
                or _xml_text(item, "weburlitem/publisher/nickname")
                or _xml_text(item, "mmreader/publisher/nickname")
                or _xml_text(item, "weburlitem/nickname")
            ).strip()
            link_source_wxid = (
                _xml_text(item, "weburlitem/appmsgshareitem/src_username")
                or _xml_text(item, "appmsgshareitem/src_username")
                or _xml_text(item, "weburlitem/sourceusername")
                or _xml_text(item, "sourceusername")
                or _xml_text(item, "dataitemsource/sourceusername")
                or _xml_text(item, "weburlitem/publisher/username")
                or _xml_text(item, "mmreader/publisher/username")
            ).strip()
            raw_link_app_name = (
                _xml_text(item, "weburlitem/appname")
                or _xml_text(item, "dataitemsource/appname")
                or _xml_text(item, "appname")
            ).strip()
            inferred_app = _infer_link_app_name(link_url, link_source_name, raw_link_app_name, link_source_wxid)
            effective_source = link_source_name or raw_link_app_name
            if effective_source:
                entry["source_name"] = effective_source
            if _is_clean_token(link_source_wxid, max_len=128):
                entry["source_wxid"] = link_source_wxid
            if inferred_app:
                entry["app_name"] = inferred_app
            link_thumb_url = html.unescape(
                _xml_text(item, "weburlitem/thumburl")
                or _xml_text(item, "weburlitem/appmsgshareitem/cover")
                or _xml_text(item, "thumburl")
                or _xml_text(item, "weburlitem/cover")
            ).strip()
            if link_thumb_url.startswith(("http://", "https://")) and _is_clean_token(link_thumb_url, max_len=2048):
                entry["thumb_url"] = link_thumb_url
        cdn_data_url = html.unescape(
            _xml_text(item, "cdndataurl") or _xml_text(item, "cdn_dataurl")
        ).strip()
        if cdn_data_url.startswith(("http://", "https://")) and _is_clean_token(cdn_data_url, max_len=2048):
            entry["cdn_data_url"] = cdn_data_url
        cdn_data_key = (_xml_text(item, "cdndatakey") or _xml_text(item, "cdn_datakey")).strip()
        if _is_clean_token(cdn_data_key, max_len=128):
            entry["cdn_data_key"] = cdn_data_key
        cdn_thumb_url = html.unescape(
            _xml_text(item, "cdnthumburl") or _xml_text(item, "cdn_thumburl")
        ).strip()
        if cdn_thumb_url.startswith(("http://", "https://")) and _is_clean_token(cdn_thumb_url, max_len=2048):
            entry["cdn_thumb_url"] = cdn_thumb_url
        cdn_thumb_key = (_xml_text(item, "cdnthumbkey") or _xml_text(item, "cdn_thumbkey")).strip()
        if _is_clean_token(cdn_thumb_key, max_len=128):
            entry["cdn_thumb_key"] = cdn_thumb_key

        if ch_author:
            entry["channels_author"] = ch_author
        if ch_desc:
            entry["channels_desc"] = ch_desc
        if ch_cover.startswith(("http://", "https://")) and _is_clean_token(ch_cover, max_len=2048):
            entry["cover_url"] = ch_cover
        if item_type == "sticker":
            emo_meta = _extract_record_item_emoji_meta(item, raw_datadesc, raw_datatitle)
            emo_md5 = emo_meta.get("md5", "")
            if emo_md5 and _is_clean_token(emo_md5, max_len=64) and not entry.get("md5"):
                entry["md5"] = emo_md5
            for url_key in ("cdn_url", "extern_url", "encrypt_url", "thumb_url"):
                u_val = emo_meta.get(url_key, "")
                if u_val.startswith(("http://", "https://")) and _is_clean_token(u_val, max_len=2048):
                    entry[url_key] = u_val
            if not entry.get("cdn_url") and entry.get("cdn_data_url"):
                entry["cdn_url"] = entry["cdn_data_url"]
            if not entry.get("thumb_url") and entry.get("cdn_thumb_url"):
                entry["thumb_url"] = entry["cdn_thumb_url"]
            aes_val = emo_meta.get("aes_key", "")
            if _is_clean_token(aes_val, max_len=128):
                entry["aes_key"] = aes_val
            st_primary = (
                entry.get("cdn_url")
                or entry.get("extern_url")
                or entry.get("encrypt_url")
                or entry.get("thumb_url")
                or ""
            )
            if st_primary:
                entry["sticker_url"] = st_primary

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
    """Extract Official Account push items (including `cover_235_1` & `cover_1_1` crops) from `<mmreader><category><item>`."""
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
            it_cover_235 = _xml_text(item, "cover_235_1")
            it_cover_1_1 = _xml_text(item, "cover_1_1")
            it_cover = _xml_text(item, "cover") or it_cover_235 or it_cover_1_1 or _xml_text(item, "cover_16_9")
            if it_title or it_url:
                entry: dict[str, str] = {
                    "title": it_title,
                    "digest": it_digest,
                    "url": it_url,
                    "cover": it_cover,
                }
                if it_cover_235:
                    entry["cover_235_1"] = it_cover_235
                if it_cover_1_1:
                    entry["cover_1_1"] = it_cover_1_1
                articles.append(entry)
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
    if ref_type_num == 3:
        return "image", "[图片]"
    if ref_type_num == 34:
        return "voice", "[语音]"
    if ref_type_num in (43, 62):
        return "video", "[视频]"
    if ref_type_num == 47:
        return "sticker", "[动画表情]"
    if ref_type_num == 50:
        return "call", "[通话]"

    xml_cand = raw
    if "<" not in xml_cand and "&" in xml_cand:
        xml_cand = _unescape_xml_value(xml_cand)
    if not xml_cand.startswith("<"):
        _, stripped = split_group_sender_prefix(xml_cand, is_group=True)
        if "<" not in stripped and "&" in stripped:
            stripped = _unescape_xml_value(stripped)
        xml_cand = stripped

    ref_xml = safe_parse_xml(xml_cand) if "<" in xml_cand else None
    if ref_xml is None and "&" in xml_cand:
        unesc = _unescape_xml_value(xml_cand)
        if "<" in unesc:
            ref_xml = safe_parse_xml(unesc)

    if ref_type_num == 48:
        lnode = None
        if ref_xml is not None:
            lnode = ref_xml if ref_xml.tag == "location" else ref_xml.find("location")
        poi = (lnode.attrib.get("poiname") or lnode.attrib.get("label") or "").strip() if lnode is not None else ""
        return "location", f"[位置] {poi}".strip()
    if ref_type_num in (42, 66, 67):
        nick = (ref_xml.attrib.get("nickname") or "").strip() if ref_xml is not None else ""
        return "card", f"[名片] {nick}".strip()

    if ref_type_num == 49:
        if ref_xml is not None:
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
        if xml_cand and "<" not in xml_cand:
            return "link", f"[链接] {xml_cand}".strip()
        return "link", "[链接]"

    if ref_xml is None and xml_cand and "<" not in xml_cand:
        return ref_type, xml_cand

    return ref_type, f"[{ref_type}]"


def parse_appmsg_message(
    *,
    body: str,
    encoded_sub_type: int,
    thread_id: str,
    is_group: bool,
    local_id: int,
    svr_id: str,
    create_time: int,
    is_sender: bool,
    sender_id: str,
    sender_name: str,
    mentions: list[str],
    media_hints: dict[str, Any],
    sender_name_resolver: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Parse `base_type == 49` AppMsg XML payloads into canonical event envelopes."""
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
        raw_fdesc = _xml_text(feed, "desc")
        if raw_fdesc:
            fdesc = raw_fdesc
        else:
            fb_title = "" if _is_finder_upgrade_placeholder(title) else title
            fb_des = "" if _is_finder_upgrade_placeholder(des) else des
            fdesc = fb_title or fb_des
        obj_id = _xml_text(feed, "objectId")
        obj_nonce_id = _xml_text(feed, "objectNonceId")
        feed_decode_key = (
            _xml_text(feed, "decodeKey")
            or _xml_text(feed, "decode_key")
            or _xml_text(feed, "videoDecodeKey")
            or _xml_text(feed, "encKey")
        )
        avatar = _xml_text(feed, "avatar") or _xml_text(feed, "headUrl")
        media_nodes = feed.findall(".//mediaList/media") if feed is not None else []
        media_items: list[dict[str, Any]] = []
        for idx, mnode in enumerate(media_nodes):
            m_type_num = _safe_int(_xml_text(mnode, "mediaType"), 0)
            m_url = _xml_text(mnode, "url") or _xml_text(mnode, "fullUrl")
            m_url_tok = _xml_text(mnode, "urlToken") or _xml_text(mnode, "fullUrlToken")
            m_thumb = (
                _xml_text(mnode, "thumbUrl")
                or _xml_text(mnode, "coverUrl")
                or _xml_text(mnode, "fullCoverUrl")
                or _xml_text(mnode, "fullThumbUrl")
            )
            m_thumb_tok = (
                _xml_text(mnode, "thumbUrlToken")
                or _xml_text(mnode, "coverUrlToken")
                or _xml_text(mnode, "fullCoverUrlToken")
                or _xml_text(mnode, "fullThumbUrlToken")
            )
            m_decode_key = (
                _xml_text(mnode, "decodeKey")
                or _xml_text(mnode, "decode_key")
                or _xml_text(mnode, "videoDecodeKey")
                or _xml_text(mnode, "encKey")
                or feed_decode_key
            )
            m_md5 = (_xml_text(mnode, "md5sum") or _xml_text(mnode, "md5")).strip().lower()
            if not m_md5 and m_url:
                md5_match = _URL_MD5_PARAM_RE.search(m_url)
                if md5_match:
                    m_md5 = md5_match.group(1).lower()
            m_dur = _safe_float(
                _xml_text(mnode, "videoPlayLen") or _xml_text(mnode, "videoPlayDuration"),
                0.0,
            )
            m_width = int(round(_safe_float(_xml_text(mnode, "width"), 0.0)))
            m_height = int(round(_safe_float(_xml_text(mnode, "height"), 0.0)))
            m_size = int(
                round(_safe_float(_xml_text(mnode, "fileSize") or _xml_text(mnode, "fullFileSize"), 0.0))
            )
            low_m_url = m_url.lower()
            if m_type_num in (4, 9) or (
                m_type_num == 0 and (m_dur > 0 or "video" in low_m_url or "/20302/" in low_m_url)
            ):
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
                        "md5": m_md5,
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
            "object_nonce_id": obj_nonce_id,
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
        if paysubtype == 2:
            prefix_label = "[转账已过期]"
            pay_status = "expired"
        elif paysubtype == 3:
            prefix_label = "[转账已收款]"
            pay_status = "accepted"
        elif paysubtype == 4:
            prefix_label = "[转账已退还]"
            pay_status = "rejected"
        elif paysubtype == 5:
            prefix_label = "[转账已收款]"
            pay_status = "accepted_delayed"
        elif paysubtype == 7:
            prefix_label = "[转账]"
            pay_status = "pending_delayed"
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
            "claimable": bool(not is_group and not is_sender and paysubtype in (0, 1, 7)),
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
        send_id = _xml_text(pay, "sendid")
        if not send_id and native_url:
            m_sid = re.search(r"(?:^|[?&])sendid=([^&#\s]+)", html.unescape(native_url), re.IGNORECASE)
            if m_sid:
                send_id = m_sid.group(1).strip()
        text = f"[红包] {rp_title}".strip()
        payment = {
            "kind": "red_packet",
            "paysubtype": 0,
            "status": "unopened",
            "feedesc": "",
            "memo": "",
            "transfer_id": "",
            "send_id": send_id,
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
    raw_thumb_url = _xml_text(appmsg, "thumburl")
    if not raw_thumb_url.startswith(("http://", "https://")):
        cdn_thumb_cand = _xml_text(appmsg, "appattach/cdnthumburl")
        raw_thumb_url = cdn_thumb_cand if cdn_thumb_cand.startswith(("http://", "https://")) else ""
    thumb_url = raw_thumb_url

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

    oa_articles = _extract_oa_articles(root, appmsg)
    lead_cover_235 = ""
    lead_thumb_1_1 = ""
    if oa_articles:
        lead = oa_articles[0]
        url = url or lead["url"]
        title = title or lead["title"]
        des = des or lead["digest"]
        thumb_url = thumb_url or lead["cover"]
        lead_cover_235 = lead.get("cover_235_1") or lead.get("cover") or ""
        lead_thumb_1_1 = lead.get("cover_1_1", "")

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
    if lead_cover_235:
        link["cover_235_url"] = lead_cover_235
    if lead_thumb_1_1:
        link["thumb_1_1_url"] = lead_thumb_1_1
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
        mp_page_thumb = _xml_text(weapp, "weapppagethumbrawurl")
        if not thumb_url and mp_page_thumb.startswith(("http://", "https://")):
            link["thumb_url"] = mp_page_thumb
        if mp_appid or mp_user or mp_path or mp_icon.startswith(("http://", "https://")):
            mp_info: dict[str, Any] = {
                "app_id": mp_appid,
                "app_username": mp_user,
                "page_path": mp_path,
            }
            if mp_icon.startswith(("http://", "https://")):
                mp_info["icon_url"] = mp_icon
            link["mini_program"] = mp_info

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
