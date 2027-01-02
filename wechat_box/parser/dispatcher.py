"""Top-level WCDB message dispatcher routing raw `Msg_<md5>` rows by `local_type`."""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from typing import Any

from wechat_box.parser.appmsg import parse_appmsg_message
from wechat_box.parser.protobuf import (
    extract_media_hints_from_packed_info,
    extract_protobuf_strings,
)
from wechat_box.parser.xml_utils import (
    _base_payload,
    _format_pat_template,
    _format_region,
    _parse_voip_call_record,
    _safe_float,
    _safe_int,
    _xml_text,
    parse_friend_request_xml,
    parse_mentions_from_msgsource,
    parse_wx_system_text,
    safe_parse_xml,
    split_group_sender_prefix,
)
from wechat_box.sqlcipher_pool import decompress_wcdb_field

_SYS_SEND_ID_RE = re.compile(r"(?:[?&]sendid=|<sendid>)([A-Za-z0-9_-]{4,128})", re.IGNORECASE)
_SYS_TRANSFER_ID_RE = re.compile(r"(?:[?&]transferid=|<transferid>)([A-Za-z0-9_-]{4,128})", re.IGNORECASE)


def _extract_payment_notice(raw_body: str, clean_text: str, *, is_group: bool) -> dict[str, Any] | None:
    """Extract structured red-packet/transfer status clues from `10000`/`10002` system messages."""
    text = (clean_text or "").strip()
    if not text:
        return None
    raw_unesc = html.unescape(raw_body or "")
    m_sid = _SYS_SEND_ID_RE.search(raw_unesc)
    send_id = m_sid.group(1).strip() if m_sid else ""
    m_tid = _SYS_TRANSFER_ID_RE.search(raw_unesc)
    transfer_id = m_tid.group(1).strip() if m_tid else ""
    low = text.lower()

    is_rp_hint = bool(send_id) or "红包" in text or "red packet" in low
    if is_rp_hint:
        is_all_opened = any(
            k in low for k in ("已被领完", "已领完", "all claimed", "all been claimed", "all opened")
        )
        is_expired = any(k in low for k in ("已过期", "超过24小时", "expired"))
        claimed_by_self = (
            text.startswith(("你领取了", "你拆开了"))
            or low.startswith(("you claimed", "you opened", "you received"))
        )
        is_own_packet = any(
            k in low
            for k in ("领取了你的红包", "拆开了你的红包", "你的红包", "your red packet")
        )
        is_claimed = any(
            k in low for k in ("领取了", "拆开了", "claimed", "opened", "received")
        )

        status = ""
        if is_all_opened:
            status = "all_opened"
        elif is_expired:
            status = "expired"
        elif is_claimed:
            if claimed_by_self or not is_group:
                status = "opened"
            else:
                # Group partial claim by someone else: packet is still openable until all_opened
                return None

        if status:
            return {
                "kind": "red_packet",
                "status": status,
                "send_id": send_id,
                "is_own_packet": bool(is_own_packet),
                "claimed_by_self": bool(claimed_by_self),
            }

    is_tr_hint = bool(transfer_id) or "转账" in text or "收款" in text or "transfer" in low
    if is_tr_hint:
        status = ""
        if any(k in low for k in ("已过期", "超过24小时未收款", "24小时未收款", "expired")):
            status = "expired"
        elif any(k in low for k in ("已退还", "已被退还", "退回", "refunded", "returned", "declined")):
            status = "rejected"
        elif any(k in low for k in ("已收款", "已被接收", "received your transfer", "accepted your transfer")):
            status = "accepted"
        if status:
            is_own_tx = any(k in low for k in ("对方", "你的转账", "your transfer"))
            return {
                "kind": "transfer",
                "status": status,
                "transfer_id": transfer_id,
                "is_own_packet": bool(is_own_tx),
                "claimed_by_self": bool(text.startswith("你已收款") or low.startswith("you received")),
            }

    return None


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
        hd_size = _safe_int(attrib.get("hdlength"), 0)
        std_size = _safe_int(attrib.get("length"), 0)
        size = hd_size or std_size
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
            "declared_size": size,
            "hd_size": hd_size,
            "std_size": std_size,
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
        primary_md5 = (attrib.get("md5", "") or "").strip()
        raw_md5 = (attrib.get("rawmd5", "") or "").strip()
        md5 = primary_md5 or raw_md5 or media_hints["md5"]
        if md5 and not media_hints["md5"]:
            media_hints["md5"] = md5
        if raw_md5 and raw_md5 != md5:
            extra_md5s = list(media_hints.get("md5s") or [])
            if raw_md5 not in extra_md5s:
                extra_md5s.append(raw_md5)
                media_hints["md5s"] = extra_md5s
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
        if raw_md5 and raw_md5 != md5:
            media["raw_md5"] = raw_md5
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
        raw_cdn = html.unescape(attrib.get("cdnurl") or "").strip()
        raw_thumb = html.unescape(attrib.get("thumburl") or "").strip()
        cdn_url = raw_cdn or raw_thumb
        raw_encrypt = html.unescape(attrib.get("encrypturl") or "").strip()
        raw_extern = html.unescape(attrib.get("externurl") or "").strip()
        raw_extern_md5 = (attrib.get("externmd5") or "").strip().lower()
        raw_aes = (attrib.get("aeskey") or "").strip()
        if cdn_url:
            media_hints["cdn_url"] = cdn_url
        if raw_thumb:
            media_hints["thumb_url"] = raw_thumb
        if raw_encrypt:
            media_hints["encrypt_url"] = raw_encrypt
        if raw_extern:
            media_hints["extern_url"] = raw_extern
        if raw_aes:
            media_hints["aes_key"] = raw_aes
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
        if raw_thumb.startswith(("http://", "https://")):
            media["thumb_url"] = raw_thumb
        if raw_encrypt:
            media["encrypt_url"] = raw_encrypt
        if raw_extern:
            media["extern_url"] = raw_extern
        if raw_extern_md5:
            media["extern_md5"] = raw_extern_md5
        if raw_aes:
            media["aes_key"] = raw_aes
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

    # Type 49: AppMsg
    if base_type == 49:
        return parse_appmsg_message(
            body=body,
            encoded_sub_type=encoded_sub_type,
            thread_id=thread_id,
            is_group=is_group,
            local_id=local_id,
            svr_id=svr_id,
            create_time=create_time,
            is_sender=is_sender,
            sender_id=sender_id,
            sender_name=sender_name,
            mentions=mentions,
            media_hints=media_hints,
            sender_name_resolver=sender_name_resolver,
        )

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

        pay_notice = _extract_payment_notice(body, clean_sys, is_group=is_group)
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
            payment_notice=pay_notice,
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
