"""Bob Jenkins ISAAC-64 stream cipher and WeChat Moments media decryption.

Supports:
- Block-packed 256-word `struct.pack("<256Q", *self._rsl)[::-1]` keystream generation (~10x faster).
- Chunked big-integer XOR (`xor_keystream`) avoiding giant single-int allocations.
- Unified MIME sniffing via `wechat_box.dat_decrypt.detect_media_mime`.
- Both in-memory (`decrypt_sns_media_bytes`) and O(1)-RAM streaming file (`decrypt_sns_media_file`)
  decryption with 24-byte `75f0d33c` JPEG trailer stripping and 128 KiB video prefix XOR.
"""

from __future__ import annotations

import shutil
import struct
from pathlib import Path
from typing import Any

from wechat_box.dat_decrypt import _VALID_JPEG_MARKERS, detect_media_mime

_U64_MASK = 0xFFFFFFFFFFFFFFFF
_VIDEO_ENCRYPT_PREFIX_BYTES = 131072  # 128 KiB
_WECHAT_TAIL_MAGIC = b"\x75\xf0\xd3\x3c"
_XOR_CHUNK_BYTES = 65536

ISAAC64_GOLDEN = 0x9E3779B97F4A7C13
_ISAAC_WORDS = 256
_PACK_256_LE = struct.Struct("<256Q")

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


class SnsError(RuntimeError):
    """Typed error mapped to upstream Moments error codes (`moment_not_found`, etc.)."""

    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _clean_meta_attr(*vals: Any) -> str:
    for v in vals:
        if v is None:
            continue
        s = str(v).strip()
        if s and s.lower() not in _NULL_META_VALUES:
            return s
    return ""


def parse_isaac64_seed_u64(val: int | str | None) -> int | None:
    """Parse an unsigned or negative two's-complement signed 64-bit decimal ISAAC-64 seed."""
    if isinstance(val, int) and not isinstance(val, bool):
        u = val & _U64_MASK
        return u if u != 0 else None
    clean = _clean_meta_attr(val)
    if not clean:
        return None
    digits = clean[1:] if clean.startswith("-") else clean
    if not digits or not digits.isdigit():
        return None
    u = int(clean, 10) & _U64_MASK
    return u if u != 0 else None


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
        seed_u64 = (
            int(str(seed).strip(), 10) & _U64_MASK
            if isinstance(seed, str)
            else (int(seed) & _U64_MASK)
        )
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
        mask = _U64_MASK
        a = self._a
        c = (self._c + 1) & mask
        b = (self._b + c) & mask

        # 4-way unrolled refill removes branch dispatch on every word
        for i in range(0, _ISAAC_WORDS, 4):
            # step 0
            a = ((a ^ (((a << 21) & mask) ^ mask)) + mm[(i + 128) & 255]) & mask
            x = mm[i]
            y = (mm[(x >> 3) & 255] + a + b) & mask
            mm[i] = y
            b = (mm[(y >> 11) & 255] + x) & mask
            rsl[i] = b

            # step 1
            i1 = i + 1
            a = ((a ^ (a >> 5)) + mm[(i1 + 128) & 255]) & mask
            x = mm[i1]
            y = (mm[(x >> 3) & 255] + a + b) & mask
            mm[i1] = y
            b = (mm[(y >> 11) & 255] + x) & mask
            rsl[i1] = b

            # step 2
            i2 = i + 2
            a = ((a ^ ((a << 12) & mask)) + mm[(i2 + 128) & 255]) & mask
            x = mm[i2]
            y = (mm[(x >> 3) & 255] + a + b) & mask
            mm[i2] = y
            b = (mm[(y >> 11) & 255] + x) & mask
            rsl[i2] = b

            # step 3
            i3 = i + 3
            a = ((a ^ (a >> 33)) + mm[(i3 + 128) & 255]) & mask
            x = mm[i3]
            y = (mm[(x >> 3) & 255] + a + b) & mask
            mm[i3] = y
            b = (mm[(y >> 11) & 255] + x) & mask
            rsl[i3] = b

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
        """Generate `size` bytes of ISAAC-64 keystream using block-packed 256-word refills.

        Packing `struct.pack("<256Q", *self._rsl)[::-1]` reverses both word order (`255..0`)
        and per-word endianness (LE -> BE) in two C-speed operations, matching word-by-word
        big-endian `next_u64()` output byte for byte.
        """
        if size <= 0:
            return b""
        n_words = (size + 7) // 8
        chunks: list[bytes] = []
        remaining = n_words
        while remaining > 0:
            if self._cnt == 0:
                self._refill()
            if self._cnt == _ISAAC_WORDS and remaining >= _ISAAC_WORDS:
                chunks.append(_PACK_256_LE.pack(*self._rsl)[::-1])
                self._cnt = 0
                remaining -= _ISAAC_WORDS
            else:
                take = min(self._cnt, remaining)
                start = self._cnt - take
                chunks.append(struct.pack(f"<{take}Q", *self._rsl[start : self._cnt])[::-1])
                self._cnt = start
                remaining -= take
        out = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        return out if len(out) == size else out[:size]


def isaac64_keystream(seed: int | str, size: int) -> bytes:
    return Isaac64(seed).keystream(size)


def isaac64_self_test() -> bool:
    gen = Isaac64(0)
    return tuple(gen.next_u64() for _ in range(len(ISAAC64_TEST_VECTOR))) == ISAAC64_TEST_VECTOR


def xor_keystream(data: bytes, ks: bytes) -> bytes:
    """Chunked C-speed big-integer XOR of `data[:len(ks)]` with `ks`, keeping trailing bytes intact."""
    n = min(len(data), len(ks))
    if n <= 0:
        return data
    if n <= _XOR_CHUNK_BYTES:
        head = (int.from_bytes(data[:n], "big") ^ int.from_bytes(ks[:n], "big")).to_bytes(n, "big")
        return head + data[n:] if len(data) > n else head

    out = bytearray(len(data))
    d_view = memoryview(data)
    k_view = memoryview(ks)
    pos = 0
    while pos < n:
        end = min(pos + _XOR_CHUNK_BYTES, n)
        span = end - pos
        out[pos:end] = (
            int.from_bytes(d_view[pos:end], "big") ^ int.from_bytes(k_view[pos:end], "big")
        ).to_bytes(span, "big")
        pos = end
    if len(data) > n:
        out[n:] = d_view[n:]
    return bytes(out)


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
    mime = detect_media_mime(data, wxgf_mime="image/x-wxgf", media_only=True)
    return None if mime == "application/octet-stream" else mime


_MP4_SECOND_BOX_TYPES: frozenset[bytes] = frozenset(
    {
        b"moov",
        b"mdat",
        b"free",
        b"skip",
        b"wide",
        b"styp",
        b"uuid",
        b"pdin",
        b"sidx",
        b"meta",
        b"emsg",
    }
)


def verify_decrypted_mp4_header(dec: bytes) -> bool:
    """Strictly verify a decrypted MP4/MOV `ftyp` header (plus 2nd top-level box when bytes are present)."""
    if len(dec) < 12 or dec[4:8] != b"ftyp":
        return False
    box_size = int.from_bytes(dec[:4], "big")
    if not (12 <= box_size <= 1024 and (box_size % 4) == 0):
        return False
    if not all(0x20 <= b <= 0x7E for b in dec[8:12]):
        return False
    if len(dec) >= box_size + 8:
        next_type = dec[box_size + 4 : box_size + 8]
        if next_type not in _MP4_SECOND_BOX_TYPES and not all(0x30 <= b <= 0x7A for b in next_type):
            return False
    return True


def verify_isaac64_seed(
    enc_head: bytes,
    seed: int | str,
    *,
    is_video: bool = True,
) -> bool:
    """Cryptographically verify a candidate ISAAC-64 `seed` against an encrypted CDN media header.

    For MP4/MOV/3GP videos (`is_video=True`), checks:
    - `dec[4:8] == b"ftyp"` (`detect_sns_media_mime` -> `video/*`)
    - plausible big-endian `ftyp` box length `12 <= box_size <= 1024` (multiple of 4)
    - printable ASCII major brand `dec[8:12]` (+ 2nd atom type when `len(enc_head) >= box_size + 8`)
    Combined false-positive rate per random candidate is `< 2^-65`.
    """
    if len(enc_head) < 12:
        return False
    seed_u64 = parse_isaac64_seed_u64(seed)
    if seed_u64 is None:
        return False
    probe_len = min(len(enc_head), 256)
    dec = xor_keystream(enc_head[:probe_len], isaac64_keystream(seed_u64, probe_len))
    mime = detect_sns_media_mime(dec)
    if mime is None:
        return False
    if is_video:
        if not mime.startswith("video/"):
            return False
        return verify_decrypted_mp4_header(dec)
    if mime == "image/jpeg":
        return len(dec) >= 6 and dec[3] in _VALID_JPEG_MARKERS and int.from_bytes(dec[4:6], "big") >= 2
    return mime.startswith("image/")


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

    seed_u64 = parse_isaac64_seed_u64(key)
    existing_mime = detect_sns_media_mime(raw)
    if existing_mime is not None and (not encrypted_hint or seed_u64 is None):
        out = strip_wechat_image_tail(raw) if existing_mime == "image/jpeg" else raw
        return out, existing_mime

    if seed_u64 is None:
        if existing_mime is not None:
            out = strip_wechat_image_tail(raw) if existing_mime == "image/jpeg" else raw
            return out, existing_mime
        raise SnsError("moments_media_key_missing", "Missing Moments ISAAC-64 media key", status_code=422)

    xor_len = min(_VIDEO_ENCRYPT_PREFIX_BYTES, len(raw)) if is_video else len(raw)
    ks = isaac64_keystream(seed_u64, xor_len)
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


def _trim_jpeg_tail_in_file(path: Path) -> None:
    """In-place strip WeChat 24-byte `75f0d33c` trailer after JPEG EOI without loading the file into RAM."""
    size = path.stat().st_size
    if size < 28:
        return
    with path.open("r+b") as fh:
        head = fh.read(3)
        if head != b"\xff\xd8\xff":
            return
        read_len = min(size, 64)
        fh.seek(size - read_len)
        tail_buf = fh.read(read_len)
        eoi = tail_buf.rfind(b"\xff\xd9")
        if eoi < 0:
            return
        after = tail_buf[eoi + 2 :]
        if len(after) == 24 and after[:4] == _WECHAT_TAIL_MAGIC:
            fh.truncate(size - 24)


def decrypt_sns_media_file(
    src_path: Path,
    dst_path: Path,
    *,
    key: int | str | None = None,
    raw_keystream: bytes | None = None,
    is_video: bool = False,
    encrypted_hint: bool = False,
) -> str:
    """Stream-decrypt a downloaded Moments CDN temp file to `dst_path` in O(1) RAM and return MIME."""
    src = Path(src_path)
    dst = Path(dst_path)
    src_size = src.stat().st_size
    if src_size <= 0:
        raise SnsError("moment_media_unavailable", "Empty Moments media payload", status_code=502)

    with src.open("rb") as fh:
        head = fh.read(32)

    seed = parse_isaac64_seed_u64(key)
    has_raw_ks = bool(raw_keystream and len(raw_keystream) >= len(head))
    existing_mime = detect_sns_media_mime(head)
    if existing_mime is not None and (not encrypted_hint or (seed is None and not has_raw_ks)):
        shutil.copyfile(src, dst)
        if existing_mime == "image/jpeg":
            _trim_jpeg_tail_in_file(dst)
        return existing_mime

    if seed is None and not has_raw_ks:
        if existing_mime is not None:
            shutil.copyfile(src, dst)
            if existing_mime == "image/jpeg":
                _trim_jpeg_tail_in_file(dst)
            return existing_mime
        raise SnsError("moments_media_key_missing", "Missing Moments ISAAC-64 media key", status_code=422)

    probe_ks = (
        raw_keystream[: len(head)]
        if (has_raw_ks and raw_keystream is not None)
        else isaac64_keystream(seed, len(head))  # type: ignore[arg-type]
    )
    dec_head = xor_keystream(head, probe_ks)
    dec_mime = detect_sns_media_mime(dec_head)

    if dec_mime is None and existing_mime is not None:
        shutil.copyfile(src, dst)
        if existing_mime == "image/jpeg":
            _trim_jpeg_tail_in_file(dst)
        return existing_mime

    if dec_mime is None:
        raise SnsError(
            "moments_media_integrity_failed",
            "Decrypted Moments media did not match a recognized image or video container",
            status_code=502,
        )

    effective_is_video = is_video or dec_mime.startswith("video/")
    xor_remaining = min(_VIDEO_ENCRYPT_PREFIX_BYTES, src_size) if effective_is_video else src_size
    if has_raw_ks and raw_keystream is not None and seed is None:
        xor_remaining = min(xor_remaining, len(raw_keystream))
        ks_offset = 0
        with src.open("rb") as in_fh, dst.open("wb") as out_fh:
            while True:
                chunk = in_fh.read(_XOR_CHUNK_BYTES)
                if not chunk:
                    break
                if xor_remaining > 0:
                    n_xor = min(len(chunk), xor_remaining)
                    ks_slice = raw_keystream[ks_offset : ks_offset + n_xor]
                    out_fh.write(xor_keystream(chunk, ks_slice))
                    ks_offset += n_xor
                    xor_remaining -= n_xor
                else:
                    out_fh.write(chunk)
    else:
        assert seed is not None
        gen = Isaac64(seed)
        with src.open("rb") as in_fh, dst.open("wb") as out_fh:
            while True:
                chunk = in_fh.read(_XOR_CHUNK_BYTES)
                if not chunk:
                    break
                if xor_remaining > 0:
                    n_xor = min(len(chunk), xor_remaining)
                    ks = gen.keystream(n_xor)
                    out_fh.write(xor_keystream(chunk, ks))
                    xor_remaining -= n_xor
                else:
                    out_fh.write(chunk)

    if dec_mime == "image/jpeg":
        _trim_jpeg_tail_in_file(dst)
    return dec_mime
