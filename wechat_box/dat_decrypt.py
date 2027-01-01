"""WeChat 4.x `.dat` media decryption (V3 single-byte XOR & V4 AES-128-ECB + XOR).

Supports:
- Plaintext passthrough when media is already unencrypted.
- V3 single-byte XOR auto-discovery against JPEG, PNG, GIF, WebP, BMP, and MP4 signatures.
- V4 (`\\x07\\x08V1\\x08\\x07` and `\\x07\\x08V2\\x08\\x07`) 15-byte header + AES-128-ECB head +
  raw middle + XOR tail decryption.
- Byte-range streaming (`stream_decrypted_dat`) for HTTP `Range` (`206 Partial Content`).
"""

from __future__ import annotations

import os
import struct
from collections.abc import Iterator
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

V4_MAGIC_V1 = b"\x07\x08V1\x08\x07"
V4_MAGIC_V2 = b"\x07\x08V2\x08\x07"
V4_HEADER_SIZE = 15

# Default WeChat 4.x V1 AES-128-ECB key (`md5("0")[:16]`)
DEFAULT_V4_V1_AES_KEY = b"cfcd208495d565ef"

# Valid JPEG marker bytes immediately following `FF D8 FF`
_VALID_JPEG_MARKERS: frozenset[int] = frozenset(
    {0xC0, 0xC2, 0xC4, 0xDB, 0xE0, 0xE1, 0xE2, 0xE3, 0xED, 0xEE, 0xFE}
)

# Known media tail signatures for inferring V4 tail `xor_key` when omitted
_TAIL_SIGNATURES: tuple[tuple[str, bytes], ...] = (
    ("image/jpeg", b"\xff\xd9"),
    ("image/png", b"IEND\xaeB`\x82"),
    ("image/gif", b"\x00\x3b"),
)


def detect_media_mime(
    data: bytes,
    *,
    wxgf_mime: str = "image/wxgf",
    media_only: bool = False,
) -> str:
    """Detect MIME type from plaintext media magic bytes (including WeChat `wxgf` containers).

    Shared across `.dat` decryption and Moments CDN media detection:
    - Set `wxgf_mime="image/x-wxgf"` and `media_only=True` for Moments image/video sniffing.
    """
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if not media_only and len(data) >= 4 and data[:4] == b"\x89PNG":
        return "image/png"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if not media_only and len(data) >= 4 and data[:4] == b"GIF8":
        return "image/gif"
    if (len(data) >= 4 and data[:4] == b"wxgf") or (len(data) >= 8 and data[1:5] == b"wxgf"):
        return wxgf_mime
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        if len(data) >= 12:
            brand = data[8:12].lower()
            if brand == b"qt  ":
                return "video/quicktime"
            if brand.startswith((b"3gp", b"3g2")):
                return "video/3gpp"
        return "video/mp4"
    if len(data) >= 14 and data[:2] == b"BM":
        if media_only or data[6:10] == b"\x00\x00\x00\x00":
            return "image/bmp"
    if media_only:
        return "application/octet-stream"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"#!SILK_V3") or data.startswith(b"\x02#!SILK_V3"):
        return "audio/silk"
    if len(data) >= 4 and data[:4] == b"OggS":
        return "audio/ogg"
    if len(data) >= 5 and data[:5] == b"%PDF-":
        return "application/pdf"
    if len(data) >= 4 and data[:4] == b"PK\x03\x04":
        return "application/zip"
    return "application/octet-stream"


def _xor_bytes(buf: bytes, key: int) -> bytes:
    key &= 0xFF
    if key == 0:
        return buf
    table = bytes(i ^ key for i in range(256))
    return buf.translate(table)


def _discover_v3_xor_key(header: bytes) -> tuple[int, str] | None:
    """Auto-discover V3 single-byte XOR key from the first 16+ bytes of a `.dat` file."""
    if len(header) < 4:
        return None

    # Check if already plaintext first
    plain_mime = detect_media_mime(header)
    if plain_mime != "application/octet-stream":
        return 0, plain_mime

    # JPEG: FF D8 FF
    k_jpg = header[0] ^ 0xFF
    if (header[1] ^ k_jpg) == 0xD8 and (header[2] ^ k_jpg) == 0xFF:
        return k_jpg, "image/jpeg"

    # PNG: 89 50 4E 47
    k_png = header[0] ^ 0x89
    if (
        (header[1] ^ k_png) == 0x50
        and (header[2] ^ k_png) == 0x4E
        and (header[3] ^ k_png) == 0x47
    ):
        return k_png, "image/png"

    # GIF: 47 49 46 38 (GIF8)
    k_gif = header[0] ^ 0x47
    if (
        (header[1] ^ k_gif) == 0x49
        and (header[2] ^ k_gif) == 0x46
        and (header[3] ^ k_gif) == 0x38
    ):
        return k_gif, "image/gif"

    # WeChat WXGF (HEVC + alpha animated/static image): 77 78 67 66 ("wxgf")
    # In WXGF headers byte 4 is header length (typically <= 0x40), helping avoid 4-byte collisions.
    if len(header) >= 5:
        k_wxgf = header[0] ^ 0x77
        if (
            (header[1] ^ k_wxgf) == 0x78
            and (header[2] ^ k_wxgf) == 0x67
            and (header[3] ^ k_wxgf) == 0x66
            and 4 <= (header[4] ^ k_wxgf) <= 128
        ):
            return k_wxgf, "image/wxgf"

    # WebP: RIFF....WEBP
    if len(header) >= 12:
        k_webp = header[0] ^ 0x52
        if (
            (header[1] ^ k_webp) == 0x49
            and (header[2] ^ k_webp) == 0x46
            and (header[3] ^ k_webp) == 0x46
            and (header[8] ^ k_webp) == 0x57
            and (header[9] ^ k_webp) == 0x45
            and (header[10] ^ k_webp) == 0x42
            and (header[11] ^ k_webp) == 0x50
        ):
            return k_webp, "image/webp"

    # MP4: ....ftyp
    if len(header) >= 8:
        k_mp4 = header[4] ^ 0x66
        if (
            (header[5] ^ k_mp4) == 0x74
            and (header[6] ^ k_mp4) == 0x79
            and (header[7] ^ k_mp4) == 0x70
        ):
            return k_mp4, "video/mp4"

    # PDF: 25 50 44 46 2D ("%PDF-")
    if len(header) >= 5:
        k_pdf = header[0] ^ 0x25
        if (
            (header[1] ^ k_pdf) == 0x50
            and (header[2] ^ k_pdf) == 0x44
            and (header[3] ^ k_pdf) == 0x46
            and (header[4] ^ k_pdf) == 0x2D
        ):
            return k_pdf, "application/pdf"

    # BMP: 42 4D + reserved 4 zero bytes at offset 6..10
    if len(header) >= 14:
        k_bmp = header[0] ^ 0x42
        if (
            (header[1] ^ k_bmp) == 0x4D
            and header[6] == k_bmp
            and header[7] == k_bmp
            and header[8] == k_bmp
            and header[9] == k_bmp
        ):
            return k_bmp, "image/bmp"

    return None


def parse_v4_aes_key(raw: str | bytes | None) -> bytes | None:
    """Parse a 16-byte V4 AES-128-ECB key from 16 raw/ASCII bytes or a 32-char hex string."""
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw if len(raw) == 16 else None
    text = raw.strip()
    if not text:
        return None
    if len(text) == 16:
        try:
            return text.encode("ascii")
        except UnicodeEncodeError:
            return None
    if len(text) == 32:
        try:
            return bytes.fromhex(text)
        except ValueError:
            return None
    return None


def verify_v4_v2_aes_key(sample_data: bytes, aes_key: bytes) -> bool:
    """Verify a candidate 16-byte AES-128-ECB key against a V4 V2 `.dat` sample buffer."""
    if len(aes_key) != 16 or len(sample_data) < V4_HEADER_SIZE + 16:
        return False
    if sample_data[:6] != V4_MAGIC_V2:
        return False

    aes_size, _xor_size = struct.unpack_from("<II", sample_data, 6)
    if aes_size < 4:
        return False

    payload = sample_data[V4_HEADER_SIZE:]
    cipher = Cipher(algorithms.AES(aes_key), modes.ECB())

    # Linux WeChat 4.1.13+ appends a full 16-byte PKCS7 padding block (`0x10 * 16`) immediately after
    # `aes_size` when `aes_size % 16 == 0` (e.g. `aes_size == 1024`). Matching all 16 bytes (`2^-128`)
    # cryptographically validates ANY V4 V2 `.dat` file regardless of inner media header format.
    rem = aes_size % 16
    if rem == 0 and aes_size >= 16 and len(payload) >= aes_size + 16:
        dec_pad = cipher.decryptor()
        extra_block = dec_pad.update(payload[aes_size : aes_size + 16]) + dec_pad.finalize()
        if extra_block == b"\x10" * 16:
            return True

    dec0 = cipher.decryptor()
    block0 = dec0.update(payload[:16]) + dec0.finalize()

    valid_header = (
        (block0[:3] == b"\xff\xd8\xff" and block0[3] in _VALID_JPEG_MARKERS)
        or block0[:8] == b"\x89PNG\r\n\x1a\n"
        or block0[:6] in (b"GIF87a", b"GIF89a")
        or (block0[:4] == b"wxgf" and 4 <= block0[4] <= 128)
        or (block0[:4] == b"RIFF" and block0[8:12] == b"WEBP")
        or (block0[:2] == b"BM" and block0[6:10] == b"\x00\x00\x00\x00")
    )
    if not valid_header:
        return False

    # When aes_size is not a multiple of 16 and the full AES section is present, verify PKCS7 padding.
    if rem != 0:
        aligned_len = ((aes_size // 16) + 1) * 16
        pad_len = 16 - rem
        if len(payload) >= aligned_len:
            dec_last = cipher.decryptor()
            last_block = dec_last.update(payload[aligned_len - 16 : aligned_len]) + dec_last.finalize()
            if last_block[-pad_len:] != bytes([pad_len] * pad_len):
                return False

    return True


def _resolve_v4_aes_key(magic: bytes, aes_key: bytes | None) -> bytes:
    if aes_key is not None:
        if len(aes_key) != 16:
            raise ValueError(f"V4 AES-128-ECB key must be 16 bytes, got {len(aes_key)}")
        return aes_key

    env_key = parse_v4_aes_key(os.environ.get("WECHAT_DAT_AES_KEY", ""))
    if env_key is not None:
        return env_key

    if magic == V4_MAGIC_V1:
        return DEFAULT_V4_V1_AES_KEY

    raise ValueError("V4 V2 .dat requires a 16-byte aes_key (or WECHAT_DAT_AES_KEY)")


def _infer_v4_tail_xor_key(tail_enc: bytes, mime: str) -> int:
    """Attempt to infer V4 tail XOR byte from known image trailer markers."""
    for sig_mime, trailer in _TAIL_SIGNATURES:
        if sig_mime != mime or len(tail_enc) < len(trailer):
            continue
        suffix = tail_enc[-len(trailer) :]
        cand = suffix[0] ^ trailer[0]
        if all((b ^ cand) == t for b, t in zip(suffix, trailer, strict=True)):
            return cand
    return 0


def _decrypt_v4(
    data: bytes,
    *,
    xor_key: int | None = None,
    aes_key: bytes | None = None,
) -> tuple[bytes, str]:
    if len(data) < V4_HEADER_SIZE:
        raise ValueError("Truncated V4 .dat header")

    magic = data[:6]
    aes_size, xor_size = struct.unpack_from("<II", data, 6)
    payload = data[V4_HEADER_SIZE:]

    if aes_size == 0 and xor_size == 0:
        return payload, detect_media_mime(payload)

    resolved_aes_key = _resolve_v4_aes_key(magic, aes_key)
    cipher = Cipher(algorithms.AES(resolved_aes_key), modes.ECB())

    aes_plain = b""
    aes_consumed = 0
    if aes_size > 0:
        if aes_size % 16 == 0:
            if len(payload) < aes_size:
                raise ValueError("Truncated V4 AES payload")
            dec = cipher.decryptor()
            aes_plain = dec.update(payload[:aes_size]) + dec.finalize()
            aes_consumed = aes_size
            # Handle optional full-block PKCS7 padding (16 bytes of 0x10) when present
            if len(payload) >= aes_size + 16 + xor_size:
                extra_dec = cipher.decryptor()
                extra_block = extra_dec.update(payload[aes_size : aes_size + 16]) + extra_dec.finalize()
                if extra_block == b"\x10" * 16:
                    aes_consumed = aes_size + 16
        else:
            aligned_len = ((aes_size // 16) + 1) * 16
            if len(payload) < aligned_len:
                raise ValueError("Truncated V4 padded AES payload")
            dec = cipher.decryptor()
            raw_aes = dec.update(payload[:aligned_len]) + dec.finalize()
            aes_plain = raw_aes[:aes_size]
            aes_consumed = aligned_len

    remaining = payload[aes_consumed:]
    if xor_size > len(remaining):
        raise ValueError(
            f"V4 xor_size ({xor_size}) exceeds remaining payload ({len(remaining)})"
        )

    if xor_size > 0:
        middle = remaining[:-xor_size]
        tail_enc = remaining[-xor_size:]
    else:
        middle = remaining
        tail_enc = b""

    head_for_mime = aes_plain if aes_plain else middle
    mime = detect_media_mime(head_for_mime)

    if tail_enc:
        resolved_xor = xor_key if xor_key is not None else _infer_v4_tail_xor_key(tail_enc, mime)
        tail_plain = _xor_bytes(tail_enc, resolved_xor)
    else:
        tail_plain = b""

    plain = aes_plain + middle + tail_plain
    if mime == "application/octet-stream":
        mime = detect_media_mime(plain)
    return plain, mime


def decrypt_dat_bytes(
    data: bytes,
    xor_key: int | None = None,
    aes_key: bytes | None = None,
) -> tuple[bytes, str]:
    """Decrypt WeChat `.dat` (V3 XOR or V4 AES-128-ECB + XOR) bytes and detect MIME type."""
    if not data:
        return b"", "application/octet-stream"

    # V4 header check
    if len(data) >= V4_HEADER_SIZE and data[:6] in (V4_MAGIC_V1, V4_MAGIC_V2):
        return _decrypt_v4(data, xor_key=xor_key, aes_key=aes_key)

    # V3 XOR (or plaintext)
    if xor_key is not None:
        plain = _xor_bytes(data, xor_key)
        return plain, detect_media_mime(plain)

    discovered = _discover_v3_xor_key(data[:32])
    if discovered is None:
        raise ValueError("Unable to auto-discover .dat XOR key from media magic header")
    key, mime = discovered
    return _xor_bytes(data, key), mime


def decrypt_dat_file(
    path: Path,
    xor_key: int | None = None,
    aes_key: bytes | None = None,
) -> tuple[bytes, str]:
    """Read and decrypt a WeChat `.dat` file from disk."""
    return decrypt_dat_bytes(Path(path).read_bytes(), xor_key=xor_key, aes_key=aes_key)


def sniff_dat_mime(
    path: Path,
    *,
    xor_key: int | None = None,
    aes_key: bytes | None = None,
) -> str:
    """Detect inner media MIME of a plaintext or V3/V4 `.dat` file using header bytes only (zero full-file read)."""
    try:
        with Path(path).open("rb") as fh:
            head = fh.read(V4_HEADER_SIZE + 32)
    except OSError:
        return "application/octet-stream"
    if not head:
        return "application/octet-stream"

    if len(head) >= V4_HEADER_SIZE and head[:6] in (V4_MAGIC_V1, V4_MAGIC_V2):
        magic = head[:6]
        aes_size, _xor_size = struct.unpack_from("<II", head, 6)
        payload = head[V4_HEADER_SIZE:]
        if aes_size == 0:
            return detect_media_mime(payload)
        if len(payload) < 16:
            return "application/octet-stream"
        try:
            resolved_aes_key = _resolve_v4_aes_key(magic, aes_key)
        except ValueError:
            return "application/octet-stream"
        cipher = Cipher(algorithms.AES(resolved_aes_key), modes.ECB())
        dec = cipher.decryptor()
        block0 = dec.update(payload[:16]) + dec.finalize()
        return detect_media_mime(block0)

    if xor_key is not None:
        return detect_media_mime(_xor_bytes(head[:32], xor_key))
    discovered = _discover_v3_xor_key(head[:32])
    return discovered[1] if discovered is not None else "application/octet-stream"


def stream_decrypted_dat(
    path: Path,
    start: int = 0,
    end: int | None = None,
    xor_key: int | None = None,
    aes_key: bytes | None = None,
    *,
    chunk_size: int = 65536,
) -> tuple[Iterator[bytes], int, str]:
    """Stream decrypted `.dat` slices for HTTP `Range` `[start..end]` inclusive.

    Returns `(byte_chunk_iterator, total_decrypted_size, mime_type)`.
    """
    file_path = Path(path)
    if start < 0:
        raise ValueError("start must be non-negative")

    with file_path.open("rb") as fh:
        head = fh.read(32)
    file_size = file_path.stat().st_size

    is_v4 = len(head) >= V4_HEADER_SIZE and head[:6] in (V4_MAGIC_V1, V4_MAGIC_V2)

    if not is_v4:
        # Stream V3 directly from disk without buffering entire file in memory
        if xor_key is not None:
            resolved_key = xor_key & 0xFF
            mime = detect_media_mime(_xor_bytes(head, resolved_key))
        else:
            discovered = _discover_v3_xor_key(head)
            if discovered is None:
                raise ValueError("Unable to auto-discover .dat XOR key from media magic header")
            resolved_key, mime = discovered

        total_size = file_size
        actual_end = total_size - 1 if end is None else min(end, total_size - 1)
        if total_size > 0 and (start >= total_size or actual_end < start):
            raise ValueError(f"Invalid byte range {start}-{actual_end} for size {total_size}")

        def _v3_iter() -> Iterator[bytes]:
            if total_size == 0:
                return
            remaining = actual_end - start + 1
            table = bytes(i ^ resolved_key for i in range(256)) if resolved_key else None
            with file_path.open("rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    buf = fh.read(min(chunk_size, remaining))
                    if not buf:
                        break
                    remaining -= len(buf)
                    yield buf.translate(table) if table is not None else buf

        return _v3_iter(), total_size, mime

    # V4 O(1)-RAM seekable streaming (AES-128-ECB head + raw middle + XOR tail)
    magic = head[:6]
    aes_size, xor_size = struct.unpack_from("<II", head, 6)
    payload_len = file_size - V4_HEADER_SIZE
    if payload_len < 0:
        raise ValueError("Truncated V4 .dat header")

    cipher: Cipher | None = None
    aes_consumed = 0
    if aes_size == 0 and xor_size == 0:
        middle_file_off = V4_HEADER_SIZE
        middle_len = payload_len
        tail_file_off = file_size
    else:
        resolved_aes_key = _resolve_v4_aes_key(magic, aes_key)
        cipher = Cipher(algorithms.AES(resolved_aes_key), modes.ECB())

        if aes_size > 0:
            if aes_size % 16 == 0:
                if payload_len < aes_size:
                    raise ValueError("Truncated V4 AES payload")
                aes_consumed = aes_size
                if payload_len >= aes_size + 16 + xor_size:
                    with file_path.open("rb") as fh:
                        fh.seek(V4_HEADER_SIZE + aes_size)
                        extra_ct = fh.read(16)
                    extra_dec = cipher.decryptor()
                    extra_block = extra_dec.update(extra_ct) + extra_dec.finalize()
                    if extra_block == b"\x10" * 16:
                        aes_consumed = aes_size + 16
            else:
                aligned_len = ((aes_size // 16) + 1) * 16
                if payload_len < aligned_len:
                    raise ValueError("Truncated V4 padded AES payload")
                aes_consumed = aligned_len

        remaining_len = payload_len - aes_consumed
        if xor_size > remaining_len:
            raise ValueError(
                f"V4 xor_size ({xor_size}) exceeds remaining payload ({remaining_len})"
            )
        middle_len = remaining_len - xor_size
        middle_file_off = V4_HEADER_SIZE + aes_consumed
        tail_file_off = middle_file_off + middle_len

    # Probe <= 32 plaintext header bytes & <= 16 encrypted tail bytes in O(1) RAM
    probe = bytearray()
    tail_suffix = b""
    tail_head_enc = b""
    with file_path.open("rb") as fh:
        if aes_size > 0 and cipher is not None:
            probe_aes_len = min(aes_size, 32)
            probe_blocks = ((probe_aes_len + 15) // 16) * 16
            fh.seek(V4_HEADER_SIZE)
            aes_head_ct = fh.read(probe_blocks)
            dec_head = cipher.decryptor()
            aes_head_plain = dec_head.update(aes_head_ct) + dec_head.finalize()
            probe.extend(aes_head_plain[:probe_aes_len])
        if len(probe) < 32 and middle_len > 0:
            fh.seek(middle_file_off)
            probe.extend(fh.read(min(middle_len, 32 - len(probe))))
        if xor_size > 0:
            suffix_len = min(xor_size, 16)
            fh.seek(file_size - suffix_len)
            tail_suffix = fh.read(suffix_len)
            if len(probe) < 32:
                fh.seek(tail_file_off)
                tail_head_enc = fh.read(min(xor_size, 32 - len(probe)))

    mime = detect_media_mime(bytes(probe))
    if xor_size > 0:
        resolved_xor = (
            (xor_key & 0xFF)
            if xor_key is not None
            else _infer_v4_tail_xor_key(tail_suffix, mime)
        )
        if mime == "application/octet-stream" and tail_head_enc:
            probe.extend(_xor_bytes(tail_head_enc, resolved_xor))
            mime = detect_media_mime(bytes(probe))
    else:
        resolved_xor = 0

    total_size = aes_size + middle_len + xor_size
    actual_end = total_size - 1 if end is None else min(end, total_size - 1)
    if total_size > 0 and (start >= total_size or actual_end < start):
        raise ValueError(f"Invalid byte range {start}-{actual_end} for size {total_size}")

    aes_region_end = aes_size
    mid_region_end = aes_size + middle_len
    aligned_chunk = max(16, (chunk_size // 16) * 16)

    def _v4_iter() -> Iterator[bytes]:
        if total_size == 0:
            return
        stop = actual_end + 1
        xor_table = bytes(i ^ resolved_xor for i in range(256)) if resolved_xor else None

        with file_path.open("rb") as fh:
            # 1. AES-128-ECB head region: logical [0, aes_size)
            if start < aes_region_end and cipher is not None:
                s = start
                e = min(stop, aes_region_end)
                cur = s
                while cur < e:
                    block_start = (cur // 16) * 16
                    # Read up to aligned_chunk bytes of full 16-byte AES blocks
                    want_end = min(e, block_start + aligned_chunk)
                    block_end = ((want_end + 15) // 16) * 16
                    fh.seek(V4_HEADER_SIZE + block_start)
                    ct = fh.read(block_end - block_start)
                    if not ct:
                        break
                    dec = cipher.decryptor()
                    pt = dec.update(ct) + dec.finalize()
                    slice_start = cur - block_start
                    slice_end = want_end - block_start
                    out_chunk = pt[slice_start:slice_end]
                    if not out_chunk:
                        break
                    yield out_chunk
                    cur = want_end

            # 2. Raw middle region: logical [aes_size, aes_size + middle_len)
            if start < mid_region_end and stop > aes_region_end:
                s = max(start, aes_region_end)
                e = min(stop, mid_region_end)
                remaining = e - s
                fh.seek(middle_file_off + (s - aes_region_end))
                while remaining > 0:
                    buf = fh.read(min(chunk_size, remaining))
                    if not buf:
                        break
                    remaining -= len(buf)
                    yield buf

            # 3. XOR tail region: logical [aes_size + middle_len, total_size)
            if stop > mid_region_end:
                s = max(start, mid_region_end)
                e = stop
                remaining = e - s
                fh.seek(tail_file_off + (s - mid_region_end))
                while remaining > 0:
                    buf = fh.read(min(chunk_size, remaining))
                    if not buf:
                        break
                    remaining -= len(buf)
                    yield buf.translate(xor_table) if xor_table is not None else buf

    return _v4_iter(), total_size, mime
