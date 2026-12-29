"""WeChat 4.x WCDB message parser package (XML + zero-codegen Wire Protobuf).

Parses raw WCDB `Msg_<md5>` rows into the canonical `message.created`, `message.revoked`,
and `message.ignored` event payloads expected by `wechatd` and `tg-bridge`.
"""

from __future__ import annotations

from wechat_box.parser.appmsg import parse_appmsg_message
from wechat_box.parser.dispatcher import parse_wcdb_message
from wechat_box.parser.protobuf import (
    extract_media_hints_from_packed_info,
    extract_protobuf_strings,
    extract_voice_transcript,
    parse_protobuf_fields,
)
from wechat_box.parser.xml_utils import (
    parse_friend_request_xml,
    parse_mentions_from_msgsource,
    parse_wx_system_text,
    safe_parse_xml,
    split_group_sender_prefix,
)

__all__ = [
    "extract_media_hints_from_packed_info",
    "extract_protobuf_strings",
    "extract_voice_transcript",
    "parse_appmsg_message",
    "parse_friend_request_xml",
    "parse_mentions_from_msgsource",
    "parse_protobuf_fields",
    "parse_wcdb_message",
    "parse_wx_system_text",
    "safe_parse_xml",
    "split_group_sender_prefix",
]
