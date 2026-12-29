"""Zero-codegen Wire Protobuf decoder and WCDB `packed_info_data` / voice-transcript extractors."""

from __future__ import annotations

import re
import struct
from typing import Any

from wechat_box.sqlcipher_pool import decompress_wcdb_field

_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_MEDIA_EXT_RE = re.compile(
    r"\.(?:dat|jpg|jpeg|png|gif|webp|wxgf|bmp|mp4|mov|silk|aud|amr|mp3|m4a|pdf|zip|docx?|xlsx?|pptx?|txt|bin)$",
    re.IGNORECASE,
)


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

    for s in strings:
        st = s.strip()
        if not st:
            continue
        if len(hints["strings"]) < 16:
            hints["strings"].append(st)
        if "<msgsource" in st:
            hints["msgsource"] = st
        elif _MD5_RE.fullmatch(st):
            low = st.lower()
            if not hints["md5"]:
                hints["md5"] = low
            if low not in hints["md5s"]:
                hints["md5s"].append(low)
        elif ("/" in st or "\\" in st or _MEDIA_EXT_RE.search(st)) and not st.startswith("http"):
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
