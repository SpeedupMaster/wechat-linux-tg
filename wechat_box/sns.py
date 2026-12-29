"""WeChat 4.x Moments (`sns/sns.db`) reader, `<TimelineObject>` XML parser, and ISAAC-64 CDN media decryptor.

Responsibilities:
- Pure-Python 64-bit Bob Jenkins ISAAC-64 CSPRNG (`0x9e3779b97f4a7c13`, two-pass `randinit(True)`,
  reverse `randrsl[255..0]` consumption, big-endian 64-bit words) verified against official test vectors.
- Moments CDN URL normalization (`http -> https`, `/150 -> /0` for full images, `token` query injection,
  `User-Agent: MicroMessenger Client`, SSRF host allowlist) and on-the-fly decryption (full-file XOR for
  images + 24-byte `75f0d33c` MD5 trailer stripping; first 128 KiB XOR for videos).
- Signed `int64` <-> unsigned `uint64` `tid` (`snsId = (createTime_ms << 23) | rand23`) conversion so
  SQLite negative 64-bit `tid` rows sort, filter, and look up losslessly by decimal `momentId`.
- `<SnsDataItem>` / `<TimelineObject>` + `<LocalExtraInfo>` XML parsing into the exact post/share/comment
  JSON schema expected by `moments.html` and `tg_bridge`.
- `SnsManager` backed by `SQLCipherPool` for feed/album/single-post queries, interaction notices
  (`SnsMessage_tmp3` / `SnsMessage`), read-state tracking, media caching, and composer upload staging.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import shutil
import struct
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from wechat_box.sqlcipher_pool import SQLCipherPool, decompress_wcdb_field

logger = logging.getLogger(__name__)

_U64_MASK = 0xFFFFFFFFFFFFFFFF
_SNS_ID_SHIFT = 23
_VIDEO_ENCRYPT_PREFIX_BYTES = 131072  # 128 KiB
_WECHAT_TAIL_MAGIC = b"\x75\xf0\xd3\x3c"

ISAAC64_GOLDEN = 0x9E3779B97F4A7C13
_ISAAC_WORDS = 256

ISAAC64_TEST_VECTOR: tuple[int, ...] = (
    0x9D39247E33776D41,
    0x2AF7398005AAA5C7,
    0x44DB015024623547,
    0x9C15F73E62A76AE2,
    0x75834465489C0C89,
    0x3290AC3A203001BF,
    0x0FBBAD1F61042279,
    0xE83A908FF2FB60CA,
)

_NULL_META_VALUES = frozenset({"", "0", "none", "null"})
_IMG_SIZE_SUFFIX_RE = re.compile(r"/(?:150|200|480)(?=$|\?)")
_ENC_TAG_KEY_RE = re.compile(r"<enc\b[^>]*\bkey=['\"](\d+)['\"]", re.IGNORECASE)
_XML_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

_ALLOWED_SNS_CDN_SUFFIXES: tuple[str, ...] = (
    ".qpic.cn",
    ".qlogo.cn",
    ".qq.com",
    ".myqcloud.com",
    ".wechat.com",
    ".weixinbridge.com",
)

_SNS_MEDIA_MAX_BYTES = 96 * 1024 * 1024
_SNS_MEDIA_DISK_CACHE_MAX_ITEMS = 96
_SNS_MEDIA_DISK_CACHE_MAX_BYTES = 128 * 1024 * 1024
_SNS_UPLOAD_TTL_SEC = 3600.0
_SNS_UPLOAD_MAX_ITEMS = 64


# ---------------------------------------------------------------------------
# ISAAC-64 stream cipher
# ---------------------------------------------------------------------------


def _isaac64_mix(
    a: int,
    b: int,
    c: int,
    d: int,
    e: int,
    f: int,
    g: int,
    h: int,
) -> tuple[int, int, int, int, int, int, int, int]:
    a = (a - e) & _U64_MASK
    f = (f ^ (h >> 9)) & _U64_MASK
    h = (h + a) & _U64_MASK
    b = (b - f) & _U64_MASK
    g = (g ^ ((a << 9) & _U64_MASK)) & _U64_MASK
    a = (a + b) & _U64_MASK
    c = (c - g) & _U64_MASK
    h = (h ^ (b >> 23)) & _U64_MASK
    b = (b + c) & _U64_MASK
    d = (d - h) & _U64_MASK
    a = (a ^ ((c << 15) & _U64_MASK)) & _U64_MASK
    c = (c + d) & _U64_MASK
    e = (e - a) & _U64_MASK
    b = (b ^ (d >> 14)) & _U64_MASK
    d = (d + e) & _U64_MASK
    f = (f - b) & _U64_MASK
    c = (c ^ ((e << 20) & _U64_MASK)) & _U64_MASK
    e = (e + f) & _U64_MASK
    g = (g - c) & _U64_MASK
    d = (d ^ (f >> 17)) & _U64_MASK
    f = (f + g) & _U64_MASK
    h = (h - d) & _U64_MASK
    e = (e ^ ((g << 14) & _U64_MASK)) & _U64_MASK
    g = (g + h) & _U64_MASK
    return a, b, c, d, e, f, g, h


class Isaac64:
    """Standard Bob Jenkins ISAAC-64 CSPRNG seeded via `randrsl[0] = uint64(seed)`."""

    __slots__ = ("_a", "_b", "_c", "_cnt", "_mm", "_rsl")

    def __init__(self, seed: int | str) -> None:
        seed_u64 = int(str(seed).strip(), 10) & _U64_MASK if isinstance(seed, str) else (int(seed) & _U64_MASK)
        rsl = [0] * _ISAAC_WORDS
        rsl[0] = seed_u64

        a = b = c = d = e = f = g = h = ISAAC64_GOLDEN
        for _ in range(4):
            a, b, c, d, e, f, g, h = _isaac64_mix(a, b, c, d, e, f, g, h)

        mm = [0] * _ISAAC_WORDS
        for i in range(0, _ISAAC_WORDS, 8):
            a = (a + rsl[i]) & _U64_MASK
            b = (b + rsl[i + 1]) & _U64_MASK
            c = (c + rsl[i + 2]) & _U64_MASK
            d = (d + rsl[i + 3]) & _U64_MASK
            e = (e + rsl[i + 4]) & _U64_MASK
            f = (f + rsl[i + 5]) & _U64_MASK
            g = (g + rsl[i + 6]) & _U64_MASK
            h = (h + rsl[i + 7]) & _U64_MASK
            a, b, c, d, e, f, g, h = _isaac64_mix(a, b, c, d, e, f, g, h)
            mm[i : i + 8] = (a, b, c, d, e, f, g, h)

        for i in range(0, _ISAAC_WORDS, 8):
            a = (a + mm[i]) & _U64_MASK
            b = (b + mm[i + 1]) & _U64_MASK
            c = (c + mm[i + 2]) & _U64_MASK
            d = (d + mm[i + 3]) & _U64_MASK
            e = (e + mm[i + 4]) & _U64_MASK
            f = (f + mm[i + 5]) & _U64_MASK
            g = (g + mm[i + 6]) & _U64_MASK
            h = (h + mm[i + 7]) & _U64_MASK
            a, b, c, d, e, f, g, h = _isaac64_mix(a, b, c, d, e, f, g, h)
            mm[i : i + 8] = (a, b, c, d, e, f, g, h)

        self._mm = mm
        self._rsl = [0] * _ISAAC_WORDS
        self._a = 0
        self._b = 0
        self._c = 0
        self._cnt = 0
        self._refill()

    def _refill(self) -> None:
        mm = self._mm
        rsl = self._rsl
        a = self._a
        c = (self._c + 1) & _U64_MASK
        b = (self._b + c) & _U64_MASK

        for i in range(_ISAAC_WORDS):
            step = i & 3
            if step == 0:
                a = (a ^ (((a << 21) & _U64_MASK) ^ _U64_MASK)) & _U64_MASK
            elif step == 1:
                a = (a ^ (a >> 5)) & _U64_MASK
            elif step == 2:
                a = (a ^ ((a << 12) & _U64_MASK)) & _U64_MASK
            else:
                a = (a ^ (a >> 33)) & _U64_MASK

            a = (a + mm[(i + 128) & 255]) & _U64_MASK
            x = mm[i]
            y = (mm[(x >> 3) & 255] + a + b) & _U64_MASK
            mm[i] = y
            b = (mm[(y >> 11) & 255] + x) & _U64_MASK
            rsl[i] = b

        self._a = a
        self._b = b
        self._c = c
        self._cnt = _ISAAC_WORDS

    def next_u64(self) -> int:
        if self._cnt == 0:
            self._refill()
        self._cnt -= 1
        return self._rsl[self._cnt]

    def keystream(self, size: int) -> bytes:
        if size <= 0:
            return b""
        n_words = (size + 7) // 8
        words = [self.next_u64() for _ in range(n_words)]
        packed = struct.pack(f">{n_words}Q", *words)
        return packed[:size]


def isaac64_keystream(seed: int | str, size: int) -> bytes:
    return Isaac64(seed).keystream(size)


def isaac64_self_test() -> bool:
    gen = Isaac64(0)
    return tuple(gen.next_u64() for _ in range(len(ISAAC64_TEST_VECTOR))) == ISAAC64_TEST_VECTOR


def xor_keystream(data: bytes, ks: bytes) -> bytes:
    """Fast C-speed big-integer XOR of `data[:len(ks)]` with `ks`, keeping trailing bytes intact."""
    n = min(len(data), len(ks))
    if n <= 0:
        return data
    head = (int.from_bytes(data[:n], "big") ^ int.from_bytes(ks[:n], "big")).to_bytes(n, "big")
    return head + data[n:] if len(data) > n else head


def strip_wechat_image_tail(body: bytes) -> bytes:
    """Strip WeChat Moments 24-byte `75f0d33c + 00000000 + md5` trailer after JPEG EOI `FFD9`."""
    if len(body) < 28 or body[:3] != b"\xff\xd8\xff":
        return body
    eoi = body.rfind(b"\xff\xd9")
    if eoi < 0:
        return body
    tail = body[eoi + 2 :]
    if len(tail) == 24 and tail[:4] == _WECHAT_TAIL_MAGIC:
        return body[: eoi + 2]
    return body


def detect_sns_media_mime(data: bytes) -> str | None:
    """Return canonical MIME type when `data` starts with a known image or video container signature."""
    if len(data) < 4:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:2] == b"BM" and len(data) >= 14:
        return "image/bmp"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"wxgf" or (len(data) >= 8 and data[1:5] == b"wxgf"):
        return "image/x-wxgf"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12].lower()
        if brand == b"qt  ":
            return "video/quicktime"
        if brand.startswith((b"3gp", b"3g2")):
            return "video/3gpp"
        return "video/mp4"
    return None


def decrypt_sns_media_bytes(
    raw: bytes,
    *,
    key: int | str | None = None,
    is_video: bool = False,
    encrypted_hint: bool = False,
) -> tuple[bytes, str]:
    """Decrypt WeChat Moments CDN image or video bytes and return `(plaintext_bytes, mime)`.

    - Plaintext payloads (when `encrypted_hint` is False and magic bytes already match) pass through untouched.
    - Encrypted images XOR the entire payload with `Isaac64(key)` and strip any 24-byte `75f0d33c` trailer.
    - Encrypted videos XOR only the first 128 KiB (`131072` bytes) with `Isaac64(key)`.
    """
    if not raw:
        raise SnsError("moment_media_unavailable", "Empty Moments media payload", status_code=502)

    clean_key = _clean_meta_attr(key)
    existing_mime = detect_sns_media_mime(raw)
    if existing_mime is not None and (not encrypted_hint or not clean_key):
        out = strip_wechat_image_tail(raw) if existing_mime == "image/jpeg" else raw
        return out, existing_mime

    if not clean_key or not clean_key.isdigit():
        if existing_mime is not None:
            out = strip_wechat_image_tail(raw) if existing_mime == "image/jpeg" else raw
            return out, existing_mime
        raise SnsError("moments_media_key_missing", "Missing Moments ISAAC-64 media key", status_code=422)

    xor_len = min(_VIDEO_ENCRYPT_PREFIX_BYTES, len(raw)) if is_video else len(raw)
    ks = isaac64_keystream(int(clean_key, 10), xor_len)
    dec = xor_keystream(raw, ks)
    dec_mime = detect_sns_media_mime(dec)

    # Fallback: if caller passed `is_video=False` on a video or vice versa, check the opposite prefix rule
    if dec_mime is None and not is_video and len(raw) > _VIDEO_ENCRYPT_PREFIX_BYTES:
        alt = xor_keystream(raw, ks[:_VIDEO_ENCRYPT_PREFIX_BYTES])
        alt_mime = detect_sns_media_mime(alt)
        if alt_mime is not None:
            return alt, alt_mime

    if dec_mime is None and existing_mime is not None:
        out = strip_wechat_image_tail(raw) if existing_mime == "image/jpeg" else raw
        return out, existing_mime

    if dec_mime is None:
        raise SnsError(
            "moments_media_integrity_failed",
            "Decrypted Moments media did not match a recognized image or video container",
            status_code=502,
        )

    if dec_mime == "image/jpeg":
        dec = strip_wechat_image_tail(dec)
    return dec, dec_mime


# ---------------------------------------------------------------------------
# snsId / tid 64-bit conversions & CDN URL helpers
# ---------------------------------------------------------------------------


class SnsError(RuntimeError):
    """Typed error mapped to upstream Moments error codes (`moment_not_found`, etc.)."""

    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def tid_to_u64(tid: int | str) -> int:
    """Convert SQLite signed `int64` (often negative) or decimal string into unsigned `uint64`."""
    if isinstance(tid, int):
        return tid & _U64_MASK
    s = str(tid or "").strip()
    if not s:
        return 0
    if s.startswith("-"):
        return int(s, 10) & _U64_MASK
    return int(s, 10) & _U64_MASK


def u64_to_signed64(u: int) -> int:
    """Convert unsigned `uint64` `momentId` into SQLite's two's-complement signed `int64`."""
    val = int(u) & _U64_MASK
    return val - (1 << 64) if val >= (1 << 63) else val


def sns_id_to_seconds(tid: int | str) -> int:
    """Extract Unix timestamp in seconds from WeChat `snsId = (createTime_ms << 23) | rand23`."""
    u = tid_to_u64(tid)
    if u <= 0:
        return 0
    ms = u >> _SNS_ID_SHIFT
    # Sanity range: 2005-01-01 .. 2039-09-07
    if 1_104_537_600_000 <= ms < (1 << 41):
        return int(ms // 1000)
    return 0


def _clean_meta_attr(*vals: Any) -> str:
    for v in vals:
        if v is None:
            continue
        s = str(v).strip()
        if s and s.lower() not in _NULL_META_VALUES:
            return s
    return ""


def _is_video_cdn_url(url: str) -> bool:
    low = (url or "").lower()
    if "vweixinthumb" in low:
        return False
    return any(tok in low for tok in ("snsvideodownload", "finder.video", "wxsnsdy", ".mp4", "video.qq.com"))


def is_allowed_sns_cdn_url(url: str, *, allow_test_hosts: bool = False) -> bool:
    s = (url or "").strip()
    if not s:
        return False
    parts = urlsplit(s)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.lower().rstrip(".")
    if allow_test_hosts and host in ("127.0.0.1", "localhost", "testserver"):
        return True
    return any(host == suf.lstrip(".") or host.endswith(suf) for suf in _ALLOWED_SNS_CDN_SUFFIXES)


def build_sns_media_url(
    raw_url: str,
    *,
    token: str = "",
    is_video: bool = False,
    variant: str = "full",
    preserve_http_for_local: bool = True,
) -> str:
    """Normalize a Moments `<media>` URL (`http -> https`, `/150 -> /0`, and `token` query injection)."""
    s = (raw_url or "").strip()
    if not s:
        return ""
    parts = urlsplit(s)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    is_local = host in ("127.0.0.1", "localhost", "testserver")
    scheme = parts.scheme.lower() if (preserve_http_for_local and is_local) else "https"
    path = parts.path
    if not is_video and variant == "full":
        path = _IMG_SIZE_SUFFIX_RE.sub("/0", path)

    clean_tok = _clean_meta_attr(token)
    query = parts.query
    if clean_tok:
        if clean_tok.startswith(("?", "&")) or ("=" in clean_tok and ("token=" in clean_tok or "encfilekey=" in clean_tok)):
            frag = clean_tok.lstrip("?&")
            if frag:
                existing_pairs = set(parse_qsl(query, keep_blank_values=True))
                new_pairs = [
                    (k, v)
                    for k, v in parse_qsl(frag, keep_blank_values=True)
                    if (k, v) not in existing_pairs
                ]
                if new_pairs:
                    extra_qs = urlencode(new_pairs)
                    query = f"{query}&{extra_qs}" if query else extra_qs
        else:
            existing_keys = {k.lower() for k, _ in parse_qsl(query, keep_blank_values=True)}
            if "token" not in existing_keys:
                tok_qs = urlencode([("token", clean_tok), ("idx", "1")])
                if is_video:
                    query = f"{tok_qs}&{query}" if query else tok_qs
                else:
                    query = f"{query}&{tok_qs}" if query else tok_qs

    return urlunsplit((scheme, parts.netloc, path, query, ""))


def normalize_sns_cache_key(url: str, variant: str) -> str:
    """Hashable cache key stripping ephemeral `token` / `idx` query params."""
    parts = urlsplit(url)
    kept = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in ("token", "idx")
    ]
    norm = urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(kept), ""))
    return hashlib.sha256(f"{variant}:{norm}".encode()).hexdigest()[:32]


# ---------------------------------------------------------------------------
# <SnsDataItem> / <TimelineObject> XML parser
# ---------------------------------------------------------------------------


def _int_val(val: Any, default: int = 0) -> int:
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return default


def _float_val(val: Any, default: float = 0.0) -> float:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return default


def _el_text(parent: ET.Element | None, path: str) -> str:
    if parent is None:
        return ""
    child = parent.find(path)
    if child is not None and child.text:
        return child.text.strip()
    return ""


def _parse_media_node(
    m_el: ET.Element,
    *,
    index: int,
    content_type: int,
    post_enc_key: str,
) -> dict[str, Any] | None:
    mtype = _int_val(_el_text(m_el, "type") or m_el.get("type"))
    url_el = m_el.find("url")
    thumb_el = m_el.find("thumb")

    full_url = (url_el.text or "").strip() if url_el is not None and url_el.text else ""
    thumb_url = (thumb_el.text or "").strip() if thumb_el is not None and thumb_el.text else ""
    if not full_url and not thumb_url:
        return None

    is_video = (
        mtype == 6
        or content_type == 15
        or _is_video_cdn_url(full_url)
    )

    url_attr_tok = url_el.get("token", "") if url_el is not None else ""
    url_attr_key = url_el.get("key", "") if url_el is not None else ""
    url_attr_enc = url_el.get("enc", "") if url_el is not None else ""

    thumb_attr_tok = thumb_el.get("token", "") if thumb_el is not None else ""
    thumb_attr_key = thumb_el.get("key", "") if thumb_el is not None else ""
    thumb_attr_enc = thumb_el.get("enc", "") if thumb_el is not None else ""

    child_tok = _el_text(m_el, "token")
    child_key = _el_text(m_el, "key") or _el_text(m_el, "enc_key")
    child_enc = _el_text(m_el, "enc")

    full_token = _clean_meta_attr(url_attr_tok, child_tok)
    thumb_token = _clean_meta_attr(thumb_attr_tok, child_tok, url_attr_tok)

    if is_video:
        # Video `url@key` is often placeholder "0"; real key sits on post `<enc key="...">`
        full_key = _clean_meta_attr(post_enc_key, url_attr_key, child_key)
        thumb_key = _clean_meta_attr(thumb_attr_key, child_key, url_attr_key)
    else:
        full_key = _clean_meta_attr(url_attr_key, child_key, post_enc_key)
        thumb_key = _clean_meta_attr(thumb_attr_key, url_attr_key, child_key, post_enc_key)

    full_enc = _clean_meta_attr(url_attr_enc, child_enc) == "1" or bool(full_key)
    thumb_enc = _clean_meta_attr(thumb_attr_enc, url_attr_enc, child_enc) == "1" or bool(thumb_key)

    size_el = m_el.find("size")
    width = _int_val(
        (size_el.get("width") if size_el is not None else None)
        or _el_text(size_el, "width")
        or _el_text(m_el, "width")
    )
    height = _int_val(
        (size_el.get("height") if size_el is not None else None)
        or _el_text(size_el, "height")
        or _el_text(m_el, "height")
    )
    dur = _float_val(_el_text(m_el, "videoDuration") or _el_text(m_el, "duration"))

    item: dict[str, Any] = {
        "index": index,
        "kind": "video" if is_video else "image",
        "full": bool(full_url),
        "_cdn": {
            "full_url": full_url or thumb_url,
            "thumb_url": thumb_url or full_url,
            "full_token": full_token,
            "thumb_token": thumb_token,
            "full_key": full_key,
            "thumb_key": thumb_key,
            "full_enc": full_enc,
            "thumb_enc": thumb_enc,
            "is_video": is_video,
        },
    }
    if width > 0:
        item["width"] = width
    if height > 0:
        item["height"] = height
    if dur > 0:
        item["durationSeconds"] = round(dur, 2) if dur % 1 else int(dur)
    return item


def _parse_share_object(
    tl: ET.Element,
    co: ET.Element | None,
    content_type: int,
    media_items: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """Parse rich share card from `<ContentObject>` and return `(share_dict_or_None, post_kind)`."""
    if co is None:
        post_kind = "video" if any(m["kind"] == "video" for m in media_items) else ("images" if media_items else "text")
        return None, post_kind

    title = _el_text(co, "title")
    desc = _el_text(co, "description")
    content_url = _el_text(co, "contentUrl")
    src_nick = (
        _el_text(tl, "sourceNickName")
        or _el_text(co, "sourceNickName")
        or _el_text(tl, "appInfo/appName")
    )
    app_id = _el_text(tl, "appInfo/id")

    # 1. WeChat Channels feed (`finderFeed`)
    ff = co.find("finderFeed")
    if ff is not None:
        nick = _el_text(ff, "nickname")
        f_desc = _el_text(ff, "desc") or title or desc
        obj_id = _el_text(ff, "objectId")
        cover_url = ""
        video_url = ""
        width = 0
        height = 0
        dur = 0.0
        for fm in ff.findall(".//media"):
            c_u = _el_text(fm, "thumbUrl") or _el_text(fm, "coverUrl")
            v_u = _el_text(fm, "url")
            if c_u and not cover_url:
                cover_url = c_u
                width = _int_val(_el_text(fm, "width"))
                height = _int_val(_el_text(fm, "height"))
            if v_u and not video_url:
                video_url = v_u
            if dur <= 0:
                dur = _float_val(_el_text(fm, "videoPlayDuration") or _el_text(fm, "videoDuration"))
        if video_url and not media_items:
            ch_media: dict[str, Any] = {
                "index": 0,
                "kind": "video",
                "full": True,
                "_cdn": {
                    "full_url": video_url,
                    "thumb_url": cover_url or video_url,
                    "full_token": "",
                    "thumb_token": "",
                    "full_key": "",
                    "thumb_key": "",
                    "full_enc": False,
                    "thumb_enc": False,
                    "is_video": True,
                },
            }
            if width > 0:
                ch_media["width"] = width
            if height > 0:
                ch_media["height"] = height
            if dur > 0:
                ch_media["durationSeconds"] = int(dur)
            media_items.append(ch_media)
        share: dict[str, Any] = {
            "kind": "channels",
            "title": f_desc or (f"{nick}的视频号动态" if nick else "视频号动态"),
            "subtitle": f"@{nick}" if nick and f_desc else "",
            "source": nick or src_nick,
            "coverUrl": cover_url,
            "itemId": obj_id,
        }
        return share, "channels"

    # 2. WeChat Channels Live (`finderLive`)
    fl = co.find("finderLive")
    if fl is not None:
        nick = _el_text(fl, "nickname")
        l_desc = _el_text(fl, "desc") or title or desc
        cover_url = _el_text(fl, "coverUrl") or _el_text(fl, "media/coverUrl")
        live_st_num = _int_val(_el_text(fl, "liveStatus"), default=0)
        live_status = "live" if live_st_num == 1 else ("ended" if live_st_num in (2, 3) else "")
        share = {
            "kind": "channels_live",
            "title": l_desc or (f"{nick}的直播" if nick else "视频号直播"),
            "subtitle": f"@{nick}" if nick and l_desc else "",
            "source": nick or src_nick,
            "coverUrl": cover_url,
            "itemId": _el_text(fl, "finderLiveID") or _el_text(fl, "finderObjectID"),
            "liveStatus": live_status,
        }
        return share, "channels_live"

    # 3. Music / Ting (`musicShareItem` / `tingListenItem` / `content_type == 42`)
    ms = co.find("musicShareItem")
    tl_item = co.find("tingListenItem")
    if ms is not None or tl_item is not None:
        singer = (
            _el_text(ms, "musicSinger")
            or _el_text(tl_item, "author")
            or desc
        )
        album = _el_text(ms, "musicAlbumName") or _el_text(tl_item, "albumName")
        cover_url = (
            _el_text(ms, "mvCoverUrl")
            or _el_text(tl_item, "coverUrl")
            or _el_text(co, "songalbumurl")
        )
        audio_url = (
            _el_text(co, "dataUrl")
            or _el_text(ms, "musicDataUrl")
            or _el_text(co, "lowBandUrl")
        )
        kind = "ting_listen" if (tl_item is not None and ms is None) else "music"
        share = {
            "kind": kind,
            "title": title or _el_text(tl_item, "title") or "音乐分享",
            "subtitle": singer,
            "album": album,
            "source": src_nick,
            "url": content_url,
            "audioUrl": audio_url,
            "coverUrl": cover_url,
            "appId": app_id,
        }
        if len(media_items) == 1 and media_items[0]["kind"] == "image":
            media_items[0]["full"] = False
        return share, kind

    # 4. Favorites Note (`noteinfo`)
    ni = co.find("noteinfo")
    if ni is not None:
        texts: list[str] = []
        for item in ni.findall(".//dataitem"):
            if item.get("datatype") == "1":
                t = _el_text(item, "datadesc")
                if t:
                    texts.append(t)
        note_body = " ".join(" ".join(texts).split())
        share = {
            "kind": "note",
            "title": title or (note_body[:80] if note_body else "收藏笔记"),
            "subtitle": desc or (note_body[:140] if title and note_body else ""),
            "source": src_nick or "微信收藏",
            "url": content_url,
        }
        if len(media_items) == 1 and media_items[0]["kind"] == "image":
            media_items[0]["full"] = False
        return share, "note"

    # 5. Mini Program (`weappInfo` / `appbrand`)
    weapp = tl.find("weappInfo") or co.find("weappInfo") or co.find("appbrand")
    if weapp is not None and (_el_text(weapp, "username") or _el_text(weapp, "appUserName")):
        w_name = _el_text(weapp, "appNickName") or src_nick
        share = {
            "kind": "mini_program",
            "title": title or desc or w_name or "小程序",
            "subtitle": desc if title else "",
            "source": w_name,
            "url": content_url,
            "appId": _el_text(weapp, "appId") or app_id,
        }
        if len(media_items) == 1 and media_items[0]["kind"] == "image":
            media_items[0]["full"] = False
        return share, "mini_program"

    # 6. Ignore Sight upgrade dummy placeholder on Type 15 videos
    low_cu = content_url.lower()
    if (
        (title in ("微信小视频", "Weixin Sight") and "upgrade" in low_cu)
        or "common_page__upgrade" in low_cu
        or "sight/upgrade" in low_cu
        or (content_type == 15 and any(m["kind"] == "video" for m in media_items))
    ):
        post_kind = "video" if any(m["kind"] == "video" for m in media_items) else "text"
        return None, post_kind

    # 7. Official Account article (`mmreadershare` or `mp.weixin.qq.com`) & general web links
    mmr = co.find("mmreadershare")
    is_oa = mmr is not None or ("mp.weixin.qq.com" in content_url.lower())
    if is_oa or content_url or (content_type in (3, 5) and (title or desc)):
        kind = "article" if is_oa else "link"
        oa_src = (
            _el_text(mmr, "nickname")
            or _el_text(tl, "publicUserName")
            or src_nick
        )
        cover_url = _el_text(mmr, "cover") or ""
        share = {
            "kind": kind,
            "title": title or desc or content_url or ("公众号文章" if is_oa else "分享链接"),
            "subtitle": desc if title else "",
            "source": oa_src,
            "url": content_url,
            "coverUrl": cover_url,
            "appId": app_id,
        }
        # Mark single share-card thumbnail as `full=False` so `moments.html` embeds it inside the card
        if len(media_items) == 1 and media_items[0]["kind"] == "image":
            media_items[0]["full"] = False
        return share, kind

    if any(m["kind"] == "video" for m in media_items):
        return None, "video"
    if media_items:
        return None, "images"
    return None, "text"


def _parse_local_extra_interactions(
    root: ET.Element,
    *,
    contact_resolver: Callable[[str], str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract `(likes, comments)` from `<LocalExtraInfo>` or `<commentList>` inside `SnsDataItem`."""
    likes: list[dict[str, Any]] = []
    comments: list[dict[str, Any]] = []
    seen_likes: set[str] = set()
    seen_comments: set[str] = set()

    def _resolve(uid: str, fb: str = "") -> str:
        if contact_resolver is not None and uid:
            resolved = contact_resolver(uid)
            if resolved and resolved != uid:
                return resolved
        return fb or uid

    extra = root.find(".//LocalExtraInfo")
    if extra is not None:
        like_parent = extra.find("like_user_list")
        if like_parent is not None:
            like_nodes = like_parent.findall("user_comment") or like_parent.findall("item")
            for uc in like_nodes:
                uid = _el_text(uc, "username")
                nick = _el_text(uc, "nickname")
                if uid and uid not in seen_likes:
                    seen_likes.add(uid)
                    likes.append({"user": uid, "name": _resolve(uid, nick)})

        cm_parent = extra.find("comment_user_list")
        if cm_parent is not None:
            cm_nodes = cm_parent.findall("user_comment") or cm_parent.findall("item")
            for pos, uc in enumerate(cm_nodes, start=1):
                uid = _el_text(uc, "username")
                nick = _el_text(uc, "nickname")
                text = _el_text(uc, "content")
                utype = _int_val(_el_text(uc, "type"), default=2)
                has_emoji = uc.find("sns_emoji_data") is not None
                has_img = uc.find("imageinfo") is not None
                if not text and not has_emoji and not has_img and utype == 1:
                    if uid and uid not in seen_likes:
                        seen_likes.add(uid)
                        likes.append({"user": uid, "name": _resolve(uid, nick)})
                    continue
                cid = (
                    _clean_meta_attr(
                        _el_text(uc, "commentId"),
                        _el_text(uc, "commentId2"),
                        _el_text(uc, "comment_id"),
                    )
                    or str(pos)
                )
                dedupe_k = f"{cid}:{uid}:{text}"
                if dedupe_k in seen_comments:
                    continue
                seen_comments.add(dedupe_k)
                rt_user = _clean_meta_attr(
                    _el_text(uc, "replyUsername"),
                    _el_text(uc, "refUsername"),
                    _el_text(uc, "reply_username"),
                )
                rt_id = _clean_meta_attr(
                    _el_text(uc, "replyCommentId"),
                    _el_text(uc, "refCommentId"),
                    _el_text(uc, "reply_comment_id"),
                    _el_text(uc, "ref_comment_id"),
                )
                cm_obj: dict[str, Any] = {
                    "id": cid,
                    "user": uid,
                    "name": _resolve(uid, nick),
                    "text": text,
                    "at": _int_val(_el_text(uc, "createTime") or _el_text(uc, "create_time")),
                    "imageCount": len(uc.findall("imageinfo")),
                    "stickers": [1] * len(uc.findall("sns_emoji_data")),
                }
                if rt_user or rt_id:
                    cm_obj["replyTo"] = {"id": rt_id, "user": rt_user}
                comments.append(cm_obj)

    return likes, comments


def parse_timeline_xml(
    raw_content: str | bytes | None,
    *,
    tid: int | str = 0,
    author: str = "",
    create_time: int = 0,
    self_wxid: str = "",
    contact_resolver: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Parse a `SnsTimeLine.content` XML cell (plain or WCDB Zstd) into a Moments post dict."""
    if raw_content is None:
        return None
    decompressed = decompress_wcdb_field(raw_content)
    if isinstance(decompressed, bytes):
        xml_text = decompressed.decode("utf-8", errors="replace")
    else:
        xml_text = str(decompressed or "")
    xml_text = _XML_ILLEGAL_CHARS_RE.sub("", xml_text).strip()
    if not xml_text:
        return None

    # Handle leading junk before first `<` if any binary prefix remained
    lt_pos = xml_text.find("<")
    if lt_pos > 0:
        xml_text = xml_text[lt_pos:]

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        # Wrap multi-root fragments if needed
        try:
            root = ET.fromstring(f"<SnsRoot>{xml_text}</SnsRoot>")
        except ET.ParseError:
            return None

    tl = root if root.tag == "TimelineObject" else root.find(".//TimelineObject")
    if tl is None:
        return None

    xml_id = _el_text(tl, "id")
    tid_u64 = tid_to_u64(tid) if tid else tid_to_u64(xml_id or 0)
    if tid_u64 <= 0 and xml_id:
        tid_u64 = tid_to_u64(xml_id)
    pid = str(tid_u64) if tid_u64 > 0 else xml_id

    author_id = (author or _el_text(tl, "username")).strip()
    raw_nick = _el_text(tl, "nickname")
    if contact_resolver is not None and author_id:
        author_name = contact_resolver(author_id) or raw_nick or author_id
    else:
        author_name = raw_nick or author_id

    ts = int(create_time or _int_val(_el_text(tl, "createTime")) or sns_id_to_seconds(tid_u64))
    text = _el_text(tl, "contentDesc")
    # Type 54 sometimes places text inside mediaList/media/description when contentDesc is empty
    co = tl.find("ContentObject")
    content_type = _int_val(_el_text(co, "type") or _el_text(co, "contentStyle"))

    enc_el = tl.find(".//enc")
    post_enc_key = ""
    if enc_el is not None:
        post_enc_key = _clean_meta_attr(enc_el.get("key"), enc_el.text)
    if not post_enc_key:
        m_enc = _ENC_TAG_KEY_RE.search(xml_text)
        if m_enc:
            post_enc_key = _clean_meta_attr(m_enc.group(1))

    media_items: list[dict[str, Any]] = []
    media_descs: list[str] = []
    if co is not None:
        ml = co.find("mediaList")
        if ml is not None:
            for idx, m_el in enumerate(ml.findall("media")):
                parsed_m = _parse_media_node(
                    m_el,
                    index=len(media_items),
                    content_type=content_type,
                    post_enc_key=post_enc_key,
                )
                if parsed_m is not None:
                    media_items.append(parsed_m)
                mdesc = _el_text(m_el, "description")
                if mdesc:
                    media_descs.append(mdesc)
                _ = idx

    if not text and content_type == 54 and media_descs:
        text = media_descs[0]

    share, post_kind = _parse_share_object(tl, co, content_type, media_items)

    loc_out: dict[str, Any] | None = None
    loc_el = tl.find("location")
    if loc_el is not None:
        city = (loc_el.get("city") or _el_text(loc_el, "city")).strip()
        poi_name = (loc_el.get("poiName") or _el_text(loc_el, "poiName")).strip()
        poi_addr = (loc_el.get("poiAddress") or _el_text(loc_el, "poiAddress")).strip()
        if city or poi_name or poi_addr:
            loc_out = {"city": city, "name": poi_name, "address": poi_addr}

    likes, comments = _parse_local_extra_interactions(root, contact_resolver=contact_resolver)
    pinned = _int_val(_el_text(tl, "isTop") or _el_text(root, "LocalExtraInfo/isTop")) > 0
    liked_by_me = bool(self_wxid) and any(lk.get("user") == self_wxid for lk in likes)

    return {
        "id": pid,
        "author": author_id,
        "authorName": author_name,
        "createdAt": ts,
        "text": text,
        "kind": post_kind,
        "media": media_items,
        "share": share,
        "location": loc_out,
        "likes": likes,
        "comments": comments,
        "likedByMe": liked_by_me,
        "pinned": pinned,
        "deleted": False,
    }


def strip_internal_moment_fields(post: dict[str, Any]) -> dict[str, Any]:
    """Return a JSON-serializable copy of `post` without internal `_cdn` keys on `media` items."""
    out = dict(post)
    raw_media = post.get("media")
    if isinstance(raw_media, list):
        clean_media: list[dict[str, Any]] = []
        for item in raw_media:
            if isinstance(item, dict):
                clean_media.append({k: v for k, v in item.items() if not k.startswith("_")})
        out["media"] = clean_media
    return out


# ---------------------------------------------------------------------------
# SnsManager: SQLite reader + CDN decrypt cache + composer upload staging
# ---------------------------------------------------------------------------


class SnsManager:
    """High-level WeChat 4.x Moments service backed by `SQLCipherPool`."""

    def __init__(
        self,
        pool: SQLCipherPool,
        *,
        cache_dir: Path | None = None,
        staging_dir: Path | None = None,
        self_wxid_fn: Callable[[], str] | None = None,
        contact_name_fn: Callable[[str], str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        allow_test_hosts: bool = False,
    ) -> None:
        self.pool = pool
        self._self_wxid_fn = self_wxid_fn or (lambda: "")
        self._contact_name_fn = contact_name_fn
        self._http_client = http_client
        self._owns_http_client = http_client is None
        self.allow_test_hosts = allow_test_hosts

        base_tmp = Path(staging_dir) if staging_dir is not None else (pool.db_storage_dir.parent / ".wxbridge_sns")
        self.cache_dir = Path(cache_dir) if cache_dir is not None else (base_tmp / "media_cache")
        self.uploads_dir = base_tmp / "uploads"

        self._media_index: OrderedDict[str, tuple[Path, str, int]] = OrderedDict()
        self._media_cache_bytes = 0
        self._media_locks: dict[str, asyncio.Lock] = {}

        self._uploads: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._feed_read_up_to: int = 0
        self._notices_read_up_to: int = 0

    @property
    def self_wxid(self) -> str:
        return str(self._self_wxid_fn() or "").strip()

    async def close(self) -> None:
        if self._owns_http_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(25.0, connect=8.0),
                follow_redirects=True,
                trust_env=True,
            )
        return self._http_client

    def find_sns_db(self) -> str | None:
        dbs = self.pool.list_databases()
        for rel in dbs:
            if Path(rel).name.lower() == "sns.db":
                return rel
        for rel in dbs:
            if "sns" in Path(rel).name.lower() and not rel.lower().endswith("fts.db"):
                return rel
        return None

    def _list_tables(self, db_rel: str) -> list[str]:
        try:
            rows = self.pool.query(db_rel, "SELECT name FROM sqlite_master WHERE type='table'")
            return [str(r["name"]) for r in rows if r.get("name")]
        except Exception as exc:
            logger.debug("Failed listing tables in %s: %s", db_rel, exc)
            return []

    def _table_columns(self, db_rel: str, table_name: str) -> set[str]:
        try:
            rows = self.pool.query(db_rel, f'PRAGMA table_info("{table_name}")')
            return {str(r["name"]) for r in rows if r.get("name")}
        except Exception:
            return set()

    def _find_timeline_table(self, db_rel: str) -> str | None:
        tables = self._list_tables(db_rel)
        for preferred in ("SnsTimeLine", "sns_timeline", "SnsTimeline"):
            if preferred in tables:
                return preferred
        for t in tables:
            if "timeline" in t.lower():
                return t
        return None

    def _find_message_table(self, db_rel: str) -> str | None:
        tables = self._list_tables(db_rel)
        for preferred in ("SnsMessage_tmp3", "SnsMessage", "SnsComment", "sns_message"):
            if preferred in tables:
                return preferred
        for t in tables:
            tl = t.lower()
            if "snsmessage" in tl or "snscomment" in tl:
                return t
        return None

    def _parse_timeline_row(self, row: dict[str, Any]) -> dict[str, Any] | None:
        raw_tid = row.get("tid", row.get("sns_id", row.get("feed_id", 0)))
        author = str(row.get("user_name") or row.get("username") or "").strip()
        ctime = _int_val(row.get("create_time", 0))
        content = row.get("content") if "content" in row else row.get("xml")
        return parse_timeline_xml(
            content,
            tid=raw_tid,
            author=author,
            create_time=ctime,
            self_wxid=self.self_wxid,
            contact_resolver=self._contact_name_fn,
        )

    def _merge_table_interactions(self, db_rel: str, posts: list[dict[str, Any]]) -> None:
        """Supplement `<LocalExtraInfo>` likes/comments with rows from `SnsMessage_tmp3` when matching `feed_id`."""
        if not posts:
            return
        msg_table = self._find_message_table(db_rel)
        if not msg_table:
            return
        cols = self._table_columns(db_rel, msg_table)
        if "feed_id" not in cols:
            return

        by_pid: dict[str, dict[str, Any]] = {str(p["id"]): p for p in posts if p.get("id")}
        if not by_pid:
            return

        signed_ids = [u64_to_signed64(int(pid, 10)) for pid in by_pid if pid.isdigit()]
        unsigned_ids = [int(pid, 10) for pid in by_pid if pid.isdigit() and int(pid, 10) < (1 << 63)]
        query_ids = sorted(set(signed_ids + unsigned_ids))
        if not query_ids:
            return

        placeholders = ",".join("?" for _ in query_ids)
        order_col = "local_id" if "local_id" in cols else ("create_time" if "create_time" in cols else "rowid")
        try:
            rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{msg_table}" WHERE feed_id IN ({placeholders}) ORDER BY "{order_col}" ASC',
                tuple(query_ids),
            )
        except Exception:
            return

        for row in rows:
            notice = self._row_to_notice(row)
            if notice is None:
                continue
            post = by_pid.get(notice["momentId"])
            if post is None:
                continue
            frm = notice["from"]
            fname = notice["fromName"]
            if notice["kind"] == "like":
                if frm and all(lk.get("user") != frm for lk in post["likes"]):
                    post["likes"].append({"user": frm, "name": fname})
                    if self.self_wxid and frm == self.self_wxid:
                        post["likedByMe"] = True
            elif notice["kind"] in ("comment", "reply"):
                cid = notice["commentId"] or notice["id"]
                txt = notice["text"]
                if any(
                    (cm.get("id") == cid and cid)
                    or (cm.get("user") == frm and cm.get("text") == txt)
                    for cm in post["comments"]
                ):
                    continue
                cm_entry: dict[str, Any] = {
                    "id": cid,
                    "user": frm,
                    "name": fname,
                    "text": txt,
                    "at": notice["at"],
                    "imageCount": 0,
                    "stickers": [],
                }
                if isinstance(notice.get("replyTo"), dict):
                    cm_entry["replyTo"] = dict(notice["replyTo"])
                post["comments"].append(cm_entry)

    def list_moments(
        self,
        *,
        author: str | None = None,
        before: str | None = None,
        pinned: bool = False,
        limit: int = 20,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        """List timeline or per-author Moments posts in reverse chronological (`tid_u64 DESC`) order."""
        cap = max(1, min(50, int(limit or 20)))
        sns_db = self.find_sns_db()
        if not sns_db:
            return {
                "items": [],
                "next": None,
                "notice": "本地尚未生成朋友圈数据库（可在下拉刷新后自动同步微信朋友圈）",
            }
        tl_table = self._find_timeline_table(sns_db)
        if not tl_table:
            return {"items": [], "next": None, "notice": ""}

        cols = self._table_columns(sns_db, tl_table)
        user_col = "user_name" if "user_name" in cols else ("username" if "username" in cols else "")
        where_parts: list[str] = []
        params: list[Any] = []
        clean_author = (author or "").strip()
        if clean_author and user_col:
            where_parts.append(f'"{user_col}" = ?')
            params.append(clean_author)

        before_u64 = tid_to_u64(before) if (before and str(before).strip().isdigit()) else None

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        # Order unsigned `tid` properly in SQLite even when high-bit timestamps are stored negative:
        # `(tid < 0) DESC, tid DESC` places all `0x8000..0xFFFF` above `0x0000..0x7FFF` in descending u64 order!
        sql = f'SELECT * FROM "{tl_table}" {where_sql} ORDER BY (tid < 0) DESC, tid DESC'
        if before_u64 is None and not pinned:
            sql += f" LIMIT {cap + 16}"
        else:
            sql += " LIMIT 500"

        try:
            rows = self.pool.query(sns_db, sql, tuple(params))
        except Exception as exc:
            logger.warning("Failed querying %s.%s: %s", sns_db, tl_table, exc)
            return {"items": [], "next": None, "notice": ""}

        matched: list[dict[str, Any]] = []
        has_more = False
        for row in rows:
            raw_tid = row.get("tid", 0)
            row_u64 = tid_to_u64(raw_tid)
            if before_u64 is not None and row_u64 >= before_u64:
                continue
            if clean_author and not user_col:
                parsed = self._parse_timeline_row(row)
                if parsed is None or parsed.get("author") != clean_author:
                    continue
            else:
                parsed = self._parse_timeline_row(row)
                if parsed is None:
                    continue
            if pinned and not parsed.get("pinned"):
                continue
            if len(matched) >= cap:
                has_more = True
                break
            matched.append(parsed)

        self._merge_table_interactions(sns_db, matched)
        next_cursor = str(matched[-1]["id"]) if (has_more and matched) else None
        items_out = matched if include_internal else [strip_internal_moment_fields(p) for p in matched]
        return {"items": items_out, "next": next_cursor, "notice": ""}

    def get_moment_raw(self, moment_id: str) -> dict[str, Any] | None:
        """Fetch a single Moment post (preserving `_cdn` metadata for media decryption)."""
        mid_s = str(moment_id or "").strip()
        if not mid_s or not mid_s.isdigit():
            return None
        sns_db = self.find_sns_db()
        if not sns_db:
            return None
        tl_table = self._find_timeline_table(sns_db)
        if not tl_table:
            return None

        target_u64 = tid_to_u64(mid_s)
        target_s64 = u64_to_signed64(target_u64)
        cands = (target_s64,) if target_s64 == target_u64 else (target_s64, target_u64)
        placeholders = ",".join("?" for _ in cands)
        try:
            rows = self.pool.query(
                sns_db,
                f'SELECT * FROM "{tl_table}" WHERE tid IN ({placeholders}) LIMIT 1',
                cands,
            )
        except Exception:
            rows = []

        if not rows:
            # Fallback scan if `tid` column had different affinity
            try:
                all_rows = self.pool.query(
                    sns_db,
                    f'SELECT * FROM "{tl_table}" ORDER BY (tid < 0) DESC, tid DESC LIMIT 300',
                )
            except Exception:
                all_rows = []
            for r in all_rows:
                if tid_to_u64(r.get("tid", 0)) == target_u64:
                    rows = [r]
                    break

        if not rows:
            return None
        parsed = self._parse_timeline_row(rows[0])
        if parsed is None:
            return None
        self._merge_table_interactions(sns_db, [parsed])
        return parsed

    def get_moment(self, moment_id: str) -> dict[str, Any] | None:
        raw = self.get_moment_raw(moment_id)
        return strip_internal_moment_fields(raw) if raw is not None else None

    def get_max_self_tid(self, self_wxid: str = "") -> int:
        """Return highest unsigned `uint64` `tid` authored by `self_wxid` (0 if none)."""
        me = (self_wxid or self.self_wxid).strip()
        if not me:
            return 0
        page = self.list_moments(author=me, limit=5, include_internal=True)
        max_u64 = 0
        for item in page.get("items") or ():
            u = tid_to_u64(item.get("id") or 0)
            if u > max_u64:
                max_u64 = u
        return max_u64

    def find_new_self_moment_after(self, after_tid: int, self_wxid: str = "") -> dict[str, Any] | None:
        """Return the newest self-authored Moment with `tid_u64 > after_tid`, if any."""
        me = (self_wxid or self.self_wxid).strip()
        if not me:
            return None
        page = self.list_moments(author=me, limit=5, include_internal=False)
        for item in page.get("items") or ():
            u = tid_to_u64(item.get("id") or 0)
            if u > int(after_tid):
                return item
        return None

    # ------------------------------------------------------------------
    # Notices & feed status
    # ------------------------------------------------------------------

    def _row_to_notice(self, row: dict[str, Any]) -> dict[str, Any] | None:
        del_flag = _int_val(row.get("del_flag", row.get("is_deleted", 0)))
        if del_flag > 0:
            return None
        local_id = _int_val(row.get("local_id", row.get("id", row.get("rowid", 0))))
        raw_feed = row.get("feed_id", row.get("sns_id", row.get("tid", 0)))
        feed_u64 = tid_to_u64(raw_feed)
        if feed_u64 <= 0:
            return None

        frm = str(row.get("from_username") or row.get("talker") or row.get("username") or "").strip()
        raw_from_nick = str(row.get("from_nickname") or row.get("nickname") or "").strip()
        if self._contact_name_fn is not None and frm:
            from_name = self._contact_name_fn(frm) or raw_from_nick or frm
        else:
            from_name = raw_from_nick or frm

        to_user = str(row.get("to_username") or row.get("reply_username") or "").strip()
        raw_content = decompress_wcdb_field(row.get("content"))
        if isinstance(raw_content, bytes):
            text = raw_content.decode("utf-8", errors="replace").strip()
        else:
            text = str(raw_content or "").strip()

        ntype = _int_val(row.get("type", 0))
        comment_id = _clean_meta_attr(row.get("comment_id"), row.get("svr_comment_id"))
        reply_comment_id = _clean_meta_attr(row.get("reply_comment_id"), row.get("ref_comment_id"))
        at_ts = _int_val(row.get("create_time", 0)) or sns_id_to_seconds(feed_u64)

        if text:
            is_reply = bool(reply_comment_id) or (
                bool(to_user) and bool(self.self_wxid) and to_user != frm
                and (to_user != self.self_wxid or bool(reply_comment_id))
            )
            # In SnsMessage_tmp3, `to_username` is often the post owner (self_wxid) even on direct comments;
            # treat it as `reply` when `reply_comment_id` is set OR when `type == 3` OR `to_username` != post owner.
            if not reply_comment_id and to_user == self.self_wxid and ntype not in (3,):
                is_reply = False
            kind = "reply" if is_reply else "comment"
        elif ntype in (4, 7, 8):
            kind = "mention"
        else:
            kind = "like"

        is_read_col = row.get("is_read", row.get("read_flag", row.get("has_read")))
        if is_read_col is not None:
            unread = _int_val(is_read_col) == 0
        else:
            unread = True
        if self._notices_read_up_to > 0 and at_ts > 0 and at_ts <= self._notices_read_up_to:
            unread = False

        nid = f"snsn_{local_id}" if local_id > 0 else f"snsn_{feed_u64}_{frm}_{at_ts}_{kind}"
        out: dict[str, Any] = {
            "id": nid,
            "localId": local_id,
            "kind": kind,
            "momentId": str(feed_u64),
            "from": frm,
            "fromName": from_name,
            "text": text,
            "commentId": comment_id or (str(local_id) if kind in ("comment", "reply") and local_id > 0 else ""),
            "at": at_ts,
            "unread": unread,
            "relatedToMe": True,
        }
        if kind == "reply" and (to_user or reply_comment_id):
            out["replyTo"] = {"id": reply_comment_id, "user": to_user}
        return out

    def list_notices(
        self,
        *,
        unread: bool = False,
        before: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        cap = max(1, min(100, int(limit or 20)))
        sns_db = self.find_sns_db()
        if not sns_db:
            return {"items": [], "next": None}
        msg_table = self._find_message_table(sns_db)
        if not msg_table:
            return {"items": [], "next": None}

        cols = self._table_columns(sns_db, msg_table)
        id_col = "local_id" if "local_id" in cols else ("id" if "id" in cols else "rowid")
        before_lid: int | None = None
        if before:
            b_clean = str(before).strip()
            if b_clean.startswith("snsn_"):
                b_clean = b_clean[5:]
            if b_clean.isdigit():
                before_lid = int(b_clean, 10)

        where_sql = f'WHERE "{id_col}" < ?' if before_lid is not None else ""
        params = (before_lid,) if before_lid is not None else ()
        sql = f'SELECT *, {id_col} AS _sort_id FROM "{msg_table}" {where_sql} ORDER BY "{id_col}" DESC LIMIT 300'
        try:
            rows = self.pool.query(sns_db, sql, params)
        except Exception as exc:
            logger.debug("Failed querying notices from %s.%s: %s", sns_db, msg_table, exc)
            return {"items": [], "next": None}

        items: list[dict[str, Any]] = []
        has_more = False
        me = self.self_wxid
        for row in rows:
            notice = self._row_to_notice(row)
            if notice is None:
                continue
            if me and notice["from"] == me:
                continue
            if unread and not notice["unread"]:
                continue
            if len(items) >= cap:
                has_more = True
                break
            items.append(notice)

        next_cur = str(items[-1]["id"]) if (has_more and items) else None
        return {"items": items, "next": next_cur}

    def mark_notices_read(self, *, up_to: int | None = None) -> dict[str, Any]:
        unread_before = self.list_notices(unread=True, limit=100).get("items") or []
        now_ts = int(time.time())
        target = int(up_to) if (up_to is not None and int(up_to) > 0) else now_ts
        if unread_before:
            max_at = max(int(n.get("at") or 0) for n in unread_before)
            target = max(target, max_at)
        self._notices_read_up_to = max(self._notices_read_up_to, target)
        return {
            "ok": True,
            "updated": len(unread_before),
            "upTo": self._notices_read_up_to,
            "remoteSync": "local_only",
        }

    def mark_feed_read(self, *, up_to: int | None = None) -> dict[str, Any]:
        now_ts = int(time.time())
        target = int(up_to) if (up_to is not None and int(up_to) > 0) else now_ts
        self._feed_read_up_to = max(self._feed_read_up_to, target)
        return {"ok": True, "upTo": self._feed_read_up_to, "cleared": True}

    def get_status(self) -> dict[str, Any]:
        unread_items = self.list_notices(unread=True, limit=100).get("items") or []
        feed_page = self.list_moments(limit=5, include_internal=False)
        me = self.self_wxid
        latest_friend: dict[str, Any] | None = None
        for p in feed_page.get("items") or ():
            if not me or p.get("author") != me:
                latest_friend = p
                break

        feed_info: dict[str, Any] = {
            "hasUnread": False,
            "latestMomentId": "",
            "author": "",
            "createdAt": 0,
            "lastReadAt": self._feed_read_up_to,
        }
        if latest_friend is not None:
            c_at = int(latest_friend.get("createdAt") or 0)
            has_unread = self._feed_read_up_to > 0 and c_at > self._feed_read_up_to
            feed_info = {
                "hasUnread": has_unread,
                "latestMomentId": str(latest_friend.get("id") or ""),
                "author": str(latest_friend.get("author") or ""),
                "createdAt": c_at,
                "lastReadAt": self._feed_read_up_to,
            }

        return {
            "ok": True,
            "unreadNoticeCount": len(unread_items),
            "feed": feed_info,
        }

    # ------------------------------------------------------------------
    # Cover lookup (best-effort read-only from sns.db)
    # ------------------------------------------------------------------

    async def fetch_cover(self, wxid: str = "") -> tuple[bytes, str, str] | None:
        """Attempt to read & decrypt personal/friend Moments cover from `sns.db` (`SnsCover` / `SnsExt`)."""
        target = (wxid or self.self_wxid).strip()
        sns_db = self.find_sns_db()
        if not sns_db:
            return None
        tables = self._list_tables(sns_db)
        cover_url = ""
        cover_token = ""
        cover_key = ""
        for tname in tables:
            tl = tname.lower()
            if not any(k in tl for k in ("cover", "ext", "config", "bg")):
                continue
            cols = self._table_columns(sns_db, tname)
            user_col = next((c for c in ("user_name", "username", "wxid") if c in cols), "")
            try:
                if target and user_col:
                    rows = self.pool.query(sns_db, f'SELECT * FROM "{tname}" WHERE "{user_col}" = ? LIMIT 10', (target,))
                else:
                    rows = self.pool.query(sns_db, f'SELECT * FROM "{tname}" LIMIT 20')
            except Exception:
                continue
            for row in rows:
                kv_key = str(row.get("key") or row.get("cfg_key") or "").strip().lower()
                if kv_key and any(w in kv_key for w in ("bg_url", "cover_url", "sns_bg", "bgurl", "coverurl")):
                    for vcol in ("str_value", "value", "val"):
                        raw_v = row.get(vcol)
                        if raw_v:
                            dec_v = decompress_wcdb_field(raw_v)
                            s_val = (
                                dec_v.decode("utf-8", errors="replace").strip()
                                if isinstance(dec_v, bytes)
                                else str(dec_v or "").strip()
                            )
                            if s_val.startswith(("http://", "https://")):
                                cover_url = s_val
                                break
                for k, val in row.items():
                    kl = k.lower()
                    if any(w in kl for w in ("bg_url", "cover_url", "sns_bg", "bgurl", "coverurl")) and val:
                        dec_v = decompress_wcdb_field(val)
                        s_val = (
                            dec_v.decode("utf-8", errors="replace").strip()
                            if isinstance(dec_v, bytes)
                            else str(dec_v or "").strip()
                        )
                        if s_val.startswith(("http://", "https://")):
                            cover_url = s_val
                    elif "token" in kl and val:
                        cover_token = _clean_meta_attr(val) or cover_token
                    elif kl not in ("key", "cfg_key") and "key" in kl and val:
                        cand_k = _clean_meta_attr(val)
                        if cand_k.isdigit():
                            cover_key = cand_k
                if cover_url:
                    break
            if cover_url:
                break

        if not cover_url:
            return None

        raw, mime = await self._download_and_decrypt_cdn(
            raw_url=cover_url,
            token=cover_token,
            key=cover_key,
            is_video=False,
            variant="full",
            encrypted_hint=bool(cover_key),
        )
        rev = hashlib.sha256(raw).hexdigest()[:12]
        return raw, mime, rev

    # ------------------------------------------------------------------
    # Moments media CDN download + ISAAC-64 decryption + bounded disk cache
    # ------------------------------------------------------------------

    def _get_cached_disk_media(self, cache_key: str) -> tuple[Path, str] | None:
        hit = self._media_index.get(cache_key)
        if hit is None:
            return None
        path, mime, size = hit
        if not path.is_file():
            self._media_index.pop(cache_key, None)
            self._media_cache_bytes = max(0, self._media_cache_bytes - size)
            return None
        self._media_index.move_to_end(cache_key)
        return path, mime

    def _put_cached_disk_media(self, cache_key: str, raw: bytes, mime: str) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        ext = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "image/bmp": ".bmp",
            "image/x-wxgf": ".wxgf",
            "video/mp4": ".mp4",
            "video/quicktime": ".mov",
            "video/3gpp": ".3gp",
        }.get(mime, ".bin")
        out_path = self.cache_dir / f"{cache_key}{ext}"
        tmp_path = self.cache_dir / f".{cache_key}.{secrets.token_hex(4)}.tmp"
        tmp_path.write_bytes(raw)
        tmp_path.replace(out_path)

        if prev := self._media_index.pop(cache_key, None):
            self._media_cache_bytes = max(0, self._media_cache_bytes - prev[2])
            if prev[0] != out_path:
                prev[0].unlink(missing_ok=True)

        size = len(raw)
        self._media_index[cache_key] = (out_path, mime, size)
        self._media_cache_bytes += size
        while (
            len(self._media_index) > _SNS_MEDIA_DISK_CACHE_MAX_ITEMS
            or self._media_cache_bytes > _SNS_MEDIA_DISK_CACHE_MAX_BYTES
        ):
            _, (ev_path, _, ev_size) = self._media_index.popitem(last=False)
            self._media_cache_bytes = max(0, self._media_cache_bytes - ev_size)
            ev_path.unlink(missing_ok=True)
        return out_path

    async def _download_and_decrypt_cdn(
        self,
        *,
        raw_url: str,
        token: str,
        key: str,
        is_video: bool,
        variant: str,
        encrypted_hint: bool,
    ) -> tuple[bytes, str]:
        if not raw_url:
            raise SnsError("moment_media_unavailable", "Moments media URL is empty", status_code=404)
        if not is_allowed_sns_cdn_url(raw_url, allow_test_hosts=self.allow_test_hosts):
            raise SnsError(
                "moments_media_source_not_allowed",
                f"Moments media host is not an allowed WeChat CDN: {urlsplit(raw_url).hostname!r}",
                status_code=403,
            )

        req_url = build_sns_media_url(
            raw_url,
            token=token,
            is_video=is_video,
            variant=variant,
        )
        headers: dict[str, str] = {
            "User-Agent": "MicroMessenger Client",
            "Accept": "*/*",
        }
        if is_video:
            headers["Accept-Encoding"] = "identity"

        client = self._get_http_client()
        try:
            async with client.stream("GET", req_url, headers=headers) as resp:
                if resp.status_code in (401, 403, 410):
                    raise SnsError("media_expired", f"CDN returned HTTP {resp.status_code}", status_code=404)
                if resp.status_code == 404:
                    raise SnsError("moment_media_unavailable", "CDN returned HTTP 404", status_code=404)
                if resp.status_code >= 400:
                    raise SnsError(
                        "moments_media_download_failed",
                        f"CDN returned HTTP {resp.status_code}",
                        status_code=502,
                    )
                cl_hdr = (resp.headers.get("content-length") or "").strip()
                if cl_hdr.isdigit() and int(cl_hdr) > _SNS_MEDIA_MAX_BYTES:
                    raise SnsError("moments_media_too_large", "Moments media exceeds size limit", status_code=413)

                x_enc = (resp.headers.get("x-enc") or "").strip()
                buf = bytearray()
                async for chunk in resp.aiter_bytes(65536):
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > _SNS_MEDIA_MAX_BYTES:
                        raise SnsError("moments_media_too_large", "Moments media exceeds size limit", status_code=413)
                    buf.extend(chunk)
        except SnsError:
            raise
        except httpx.HTTPError as exc:
            raise SnsError("moments_media_download_failed", f"CDN request failed: {exc}", status_code=502) from exc

        is_enc = encrypted_hint or (x_enc == "1")
        return decrypt_sns_media_bytes(
            bytes(buf),
            key=key,
            is_video=is_video,
            encrypted_hint=is_enc,
        )

    async def resolve_cdn_media_file(
        self,
        *,
        cache_id: str,
        raw_url: str,
        token: str = "",
        key: str = "",
        is_video: bool = False,
        variant: str = "full",
        encrypted_hint: bool = False,
    ) -> tuple[Path, str]:
        """Download, ISAAC-64-decrypt, and disk-cache a WeChat CDN media file `(file_path, mime)`."""
        norm_var = "thumb" if variant == "thumb" else "full"
        cache_key = normalize_sns_cache_key(f"{cache_id}:{raw_url}", norm_var)
        if cached := self._get_cached_disk_media(cache_key):
            return cached

        lock = self._media_locks.get(cache_key)
        if lock is None:
            lock = asyncio.Lock()
            self._media_locks[cache_key] = lock

        try:
            async with lock:
                if cached := self._get_cached_disk_media(cache_key):
                    return cached
                raw, mime = await self._download_and_decrypt_cdn(
                    raw_url=raw_url,
                    token=token,
                    key=key,
                    is_video=is_video,
                    variant=norm_var,
                    encrypted_hint=encrypted_hint,
                )
                path = self._put_cached_disk_media(cache_key, raw, mime)
                return path, mime
        finally:
            if not lock.locked():
                self._media_locks.pop(cache_key, None)

    async def resolve_moment_media_file(
        self,
        moment_id: str,
        index: int,
        *,
        variant: str = "full",
    ) -> tuple[Path, str]:
        """Resolve, download, ISAAC-64-decrypt, and disk-cache a Moments media item `(file_path, mime)`."""
        norm_var = "thumb" if variant == "thumb" else "full"
        post = self.get_moment_raw(moment_id)
        if post is None:
            raise SnsError("moment_not_found", f"Moment {moment_id!r} not found", status_code=404)

        media_list = post.get("media") or []
        target_item: dict[str, Any] | None = None
        for item in media_list:
            if isinstance(item, dict) and int(item.get("index", -1)) == int(index):
                target_item = item
                break
        if target_item is None:
            raise SnsError(
                "moment_media_unavailable",
                f"Media index {index} not found on Moment {moment_id!r}",
                status_code=404,
            )
        if norm_var == "full" and target_item.get("full") is False:
            raise SnsError(
                "moment_media_full_not_offered",
                "Share card offers thumbnail only",
                status_code=404,
            )

        cdn = target_item.get("_cdn") or {}
        if norm_var == "thumb":
            raw_url = str(cdn.get("thumb_url") or cdn.get("full_url") or "")
            token = str(cdn.get("thumb_token") or cdn.get("full_token") or "")
            key = str(cdn.get("thumb_key") or cdn.get("full_key") or "")
            is_video = _is_video_cdn_url(raw_url)
            enc_hint = bool(cdn.get("thumb_enc"))
        else:
            raw_url = str(cdn.get("full_url") or "")
            token = str(cdn.get("full_token") or "")
            key = str(cdn.get("full_key") or "")
            is_video = bool(cdn.get("is_video"))
            enc_hint = bool(cdn.get("full_enc"))

        return await self.resolve_cdn_media_file(
            cache_id=f"{moment_id}:{index}",
            raw_url=raw_url,
            token=token,
            key=key,
            is_video=is_video,
            variant=norm_var,
            encrypted_hint=enc_hint,
        )

    # ------------------------------------------------------------------
    # Composer upload staging (`POST /v1/moments/uploads` -> `publish_moment`)
    # ------------------------------------------------------------------

    def prune_uploads(self) -> None:
        now = time.monotonic()
        for uid, rec in list(self._uploads.items()):
            if now - float(rec.get("created_at") or 0.0) > _SNS_UPLOAD_TTL_SEC:
                self.consume_upload(uid, delete_file=True)
        while len(self._uploads) > _SNS_UPLOAD_MAX_ITEMS:
            oldest_uid = next(iter(self._uploads))
            self.consume_upload(oldest_uid, delete_file=True)

    def stage_upload(
        self,
        data_or_path: bytes | Path,
        *,
        filename: str,
        kind: str = "image",
        mime: str = "",
    ) -> dict[str, Any]:
        """Persist an uploaded photo or video for upcoming `create_post` UI submission."""
        self.prune_uploads()
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        uid = f"mup_{secrets.token_hex(10)}"
        safe_name = re.sub(r"[^\w\u4e00-\u9fff._-]+", "_", Path(filename or "upload.bin").name).strip("._")
        if not safe_name:
            safe_name = "video.mp4" if kind == "video" else "photo.jpg"
        slot_dir = self.uploads_dir / uid
        slot_dir.mkdir(parents=True, exist_ok=True)
        dest = slot_dir / safe_name
        if isinstance(data_or_path, Path):
            shutil.copyfile(data_or_path, dest)
        else:
            dest.write_bytes(data_or_path)
        size = dest.stat().st_size
        rec = {
            "id": uid,
            "path": dest,
            "slot_dir": slot_dir,
            "filename": safe_name,
            "kind": kind,
            "mime": mime,
            "size": size,
            "created_at": time.monotonic(),
        }
        self._uploads[uid] = rec
        return {"id": uid, "kind": kind, "filename": safe_name, "size": size}

    def get_upload(self, upload_id: str) -> dict[str, Any] | None:
        self.prune_uploads()
        rec = self._uploads.get(str(upload_id or "").strip())
        if rec is None:
            return None
        path = rec.get("path")
        if not isinstance(path, Path) or not path.is_file():
            self._uploads.pop(str(upload_id), None)
            return None
        return rec

    def consume_upload(self, upload_id: str, *, delete_file: bool = True) -> None:
        rec = self._uploads.pop(str(upload_id or "").strip(), None)
        if rec is not None and delete_file:
            slot_dir = rec.get("slot_dir")
            if isinstance(slot_dir, Path):
                shutil.rmtree(slot_dir, ignore_errors=True)
