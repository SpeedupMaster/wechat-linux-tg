"""Zero-injection read-only SQLCipher 4 key extraction from /proc/<pid>/mem.

Anti-Goal Invariant:
- Strictly read-only (`os.O_RDONLY`) access to `/proc/<pid>/maps` and `/proc/<pid>/mem`.
- NEVER calls `ptrace`, NEVER writes to target memory, NEVER uses GDB, Frida, or `LD_PRELOAD`.

Three-tier SQLCipher 4 recovery:
- Tier 1: Scans readable heap/anonymous regions for 99-byte Salt-XOR obfuscated
  `x'<64-hex><32-hex>'` SQLCipher raw-key literals and plaintext `x'<64-hex>[<32-hex>]'` literals.
- Tier 2: Scans 8-byte aligned heap structures (`CodecContext` / key buffers) around matching
  16-byte DB salts (both inline 32-byte keys and single-hop heap pointers).
- Tier 3: Follows heap-allocated `codec_ctx -> read_ctx/write_ctx -> keyspec/key` pointers for
  WeChat 4.1.13+ where `kdf_salt` and `hmac_kdf_salt` are separate heap buffers and `keyspec`/`key`
  are obfuscated with a process-wide 32-byte cyclic XOR mask.

All candidates are cryptographically verified against Page 1 using the exact
SQLCipher v4 (`page_size=4096`, `hmac_kdf_iter=2`, `HMAC-SHA512`) specification.
"""

from __future__ import annotations

import bisect
import hashlib
import hmac
import json
import logging
import os
import re
import stat
import struct
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from wechat_box.dat_decrypt import (
    V4_HEADER_SIZE,
    V4_MAGIC_V2,
    parse_v4_aes_key,
    verify_v4_v2_aes_key,
)

logger = logging.getLogger(__name__)

SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"

SQLCIPHER4_PAGE_SIZE = 4096
SQLCIPHER4_SALT_SIZE = 16
SQLCIPHER4_IV_SIZE = 16
SQLCIPHER4_HMAC_SIZE = 64
SQLCIPHER4_RESERVE_SIZE = SQLCIPHER4_IV_SIZE + SQLCIPHER4_HMAC_SIZE  # 80 bytes
SQLCIPHER4_HMAC_KDF_ITER = 2
SQLCIPHER4_KDF_ITER = 256000
SQLCIPHER4_MAC_SALT_MASK = 0x3A

_RAW_LITERAL_RE = re.compile(rb"x'([0-9a-fA-F]{64})(?:([0-9a-fA-F]{32}))?'")
_HEX32_TOKEN_RE = re.compile(rb"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])")
_HEX16_LOWER_TOKEN_RE = re.compile(rb"(?<![0-9a-fA-F])[0-9a-f]{16}(?![0-9a-fA-F])")
_ASCII_UIN_RE = re.compile(rb"(?<!\d)-?[1-9]\d{4,10}(?!\d)")
_ACCOUNT_DIR_SUFFIX_RE = re.compile(r"^(.+)_([0-9a-fA-F]{4})$")
_MAPS_LINE_RE = re.compile(
    r"^([0-9a-fA-F]+)-([0-9a-fA-F]+)\s+([rwxps-]{4})\s+([0-9a-fA-F]+)\s+\S+\s+\d+\s*(.*)$"
)

_SKIP_PATH_PREFIXES = (
    "[vvar]",
    "[vdso]",
    "[vsyscall]",
    "/dev/",
    "/usr/share/fonts/",
)


@dataclass(frozen=True)
class MemoryRegion:
    """Single virtual memory region parsed from `/proc/<pid>/maps`."""

    start: int
    end: int
    perms: str
    offset: int
    pathname: str

    @property
    def size(self) -> int:
        return max(0, self.end - self.start)

    @property
    def readable(self) -> bool:
        return "r" in self.perms

    @property
    def writable(self) -> bool:
        return "w" in self.perms

    def is_candidate(self) -> bool:
        if not self.readable or self.size == 0:
            return False
        path = self.pathname.strip()
        if any(path.startswith(prefix) for prefix in _SKIP_PATH_PREFIXES):
            return False
        if path in ("", "[heap]", "[stack]") or path.startswith("[anon"):
            return True
        # Writable private mappings (e.g. data segments / mmap arenas) may hold CodecContext.
        if self.writable and "p" in self.perms:
            return True
        return False


@dataclass(frozen=True)
class DBTarget:
    """An encrypted SQLCipher 4 database file awaiting key recovery."""

    rel_path: str
    full_path: Path
    salt: bytes
    page1: bytes


def derive_sqlcipher4_raw_key(
    passphrase: bytes,
    salt: bytes,
    *,
    kdf_iter: int = SQLCIPHER4_KDF_ITER,
) -> bytes:
    """Derive a 32-byte SQLCipher 4 encryption key from a passphrase and 16-byte salt."""
    if len(salt) != SQLCIPHER4_SALT_SIZE:
        raise ValueError(f"Expected {SQLCIPHER4_SALT_SIZE}-byte salt, got {len(salt)}")
    return hashlib.pbkdf2_hmac("sha512", passphrase, salt, kdf_iter, dklen=32)


def derive_sqlcipher4_hmac_key(raw_key_32b: bytes, salt: bytes) -> bytes:
    """Derive the 32-byte SQLCipher 4 HMAC-SHA512 key from a 32-byte raw key and 16-byte salt."""
    if len(raw_key_32b) != 32:
        raise ValueError(f"Expected 32-byte raw key, got {len(raw_key_32b)}")
    if len(salt) != SQLCIPHER4_SALT_SIZE:
        raise ValueError(f"Expected {SQLCIPHER4_SALT_SIZE}-byte salt, got {len(salt)}")
    mac_salt = bytes(b ^ SQLCIPHER4_MAC_SALT_MASK for b in salt)
    return hashlib.pbkdf2_hmac("sha512", raw_key_32b, mac_salt, SQLCIPHER4_HMAC_KDF_ITER, dklen=32)


def parse_raw_key_literal(literal: str | bytes) -> tuple[bytes, bytes | None] | None:
    """Parse SQLCipher raw-key syntax `x'<64hex><32hex>'`, `x'<64hex>'`, or bare 64-hex.

    Returns `(raw_key_32b, optional_salt_16b)` or `None` if malformed.
    """
    raw = literal.encode("ascii") if isinstance(literal, str) else bytes(literal)
    raw = raw.strip()
    m = _RAW_LITERAL_RE.fullmatch(raw)
    if m:
        key_bytes = bytes.fromhex(m.group(1).decode("ascii"))
        salt_bytes = bytes.fromhex(m.group(2).decode("ascii")) if m.group(2) else None
        return key_bytes, salt_bytes
    if len(raw) == 64:
        try:
            return bytes.fromhex(raw.decode("ascii")), None
        except ValueError:
            return None
    if len(raw) == 96:
        try:
            return bytes.fromhex(raw[:64].decode("ascii")), bytes.fromhex(raw[64:].decode("ascii"))
        except ValueError:
            return None
    return None


def verify_sqlcipher4_page1(
    page1: bytes,
    raw_key_32b: bytes,
    *,
    page_size: int = SQLCIPHER4_PAGE_SIZE,
) -> bool:
    """Verify a 32-byte raw encryption key against SQLCipher v4 Page 1 HMAC-SHA512.

    SQLCipher v4 Page 1 layout (`page_size=4096`):
    - `[0:16]`: 16-byte public salt
    - `[16:4016]`: AES-256-CBC encrypted page payload
    - `[4016:4032]`: 16-byte IV
    - `[4032:4096]`: 64-byte `HMAC-SHA512(mac_key, page1[16:4032] + struct.pack('<I', 1))`
    """
    if len(raw_key_32b) != 32:
        return False
    if len(page1) < page_size or page_size < SQLCIPHER4_SALT_SIZE + SQLCIPHER4_RESERVE_SIZE + 16:
        return False
    if page1[: len(SQLITE_HEADER_MAGIC)] == SQLITE_HEADER_MAGIC:
        return False

    page = page1[:page_size]
    salt = page[:SQLCIPHER4_SALT_SIZE]
    mac_offset = page_size - SQLCIPHER4_HMAC_SIZE
    mac_key = derive_sqlcipher4_hmac_key(raw_key_32b, salt)

    mac_input = page[SQLCIPHER4_SALT_SIZE:mac_offset] + struct.pack("<I", 1)
    expected_mac = hmac.new(mac_key, mac_input, hashlib.sha512).digest()
    stored_mac = page[mac_offset:page_size]
    return hmac.compare_digest(expected_mac, stored_mac)


def verify_sqlcipher4_page1_passphrase(
    page1: bytes,
    passphrase: bytes,
    *,
    page_size: int = SQLCIPHER4_PAGE_SIZE,
    kdf_iter: int = SQLCIPHER4_KDF_ITER,
) -> bytes | None:
    """Verify a passphrase against SQLCipher v4 Page 1 and return the derived 32-byte raw key."""
    if len(page1) < page_size:
        return None
    salt = page1[:SQLCIPHER4_SALT_SIZE]
    raw_key = derive_sqlcipher4_raw_key(passphrase, salt, kdf_iter=kdf_iter)
    if verify_sqlcipher4_page1(page1, raw_key, page_size=page_size):
        return raw_key
    return None


def xor_with_salt_cycle(data: bytes, salt: bytes, *, start_phase: int = 0) -> bytes:
    """XOR `data` byte-for-byte with a repeating 16-byte `salt` starting at `start_phase`."""
    salt_len = len(salt)
    if salt_len == 0:
        raise ValueError("salt must not be empty")
    return bytes(b ^ salt[(start_phase + i) % salt_len] for i, b in enumerate(data))


def parse_proc_maps(maps_text: str) -> list[MemoryRegion]:
    """Parse Linux `/proc/<pid>/maps` text into a list of `MemoryRegion` objects."""
    regions: list[MemoryRegion] = []
    for line in maps_text.splitlines():
        m = _MAPS_LINE_RE.match(line.strip())
        if not m:
            continue
        start = int(m.group(1), 16)
        end = int(m.group(2), 16)
        perms = m.group(3)
        offset = int(m.group(4), 16)
        pathname = m.group(5).strip()
        regions.append(MemoryRegion(start=start, end=end, perms=perms, offset=offset, pathname=pathname))
    return regions


def _has_key_entropy(candidate: bytes) -> bool:
    """Quick pre-filter rejecting trivially zeroed or constant 32-byte buffers."""
    if len(candidate) != 32:
        return False
    return len(set(candidate)) >= 8


def scan_chunk_tier1(
    chunk: bytes,
    targets_by_salt: dict[bytes, list[DBTarget]],
    found: dict[str, bytes],
) -> None:
    """Tier 1 scan: 99-byte Salt-XOR obfuscated `x'<64hex><32hex>'` and plaintext literals."""
    unfound_salts = {
        salt: [t for t in targets if t.rel_path not in found]
        for salt, targets in targets_by_salt.items()
    }
    unfound_salts = {s: ts for s, ts in unfound_salts.items() if ts}
    if not unfound_salts:
        return

    # 1A: 99-byte Salt-XOR obfuscated `x'<64hex><32hex>'`
    # The final 33 bytes of the 99-byte literal are `<salt_hex_32>'` starting at index 66.
    for salt, targets in list(unfound_salts.items()):
        for salt_hex_bytes in (salt.hex().encode("ascii"), salt.hex().upper().encode("ascii")):
            tail_plain = salt_hex_bytes + b"'"
            tail_obf = xor_with_salt_cycle(tail_plain, salt, start_phase=66)
            search_pos = 0
            while True:
                idx = chunk.find(tail_obf, search_pos)
                if idx == -1:
                    break
                search_pos = idx + 1
                lit_start = idx - 66
                if lit_start < 0 or lit_start + 99 > len(chunk):
                    continue
                decoded = xor_with_salt_cycle(chunk[lit_start : lit_start + 99], salt, start_phase=0)
                parsed = parse_raw_key_literal(decoded)
                if not parsed:
                    continue
                raw_key, parsed_salt = parsed
                if parsed_salt is not None and parsed_salt != salt:
                    continue
                for target in targets:
                    if target.rel_path not in found and verify_sqlcipher4_page1(target.page1, raw_key):
                        found[target.rel_path] = raw_key
            if all(t.rel_path in found for t in targets):
                break

    # 1B: Plaintext `x'<64hex><32hex>'` or `x'<64hex>'` literals
    remaining_targets = [
        t for targets in targets_by_salt.values() for t in targets if t.rel_path not in found
    ]
    if not remaining_targets:
        return

    for match in _RAW_LITERAL_RE.finditer(chunk):
        raw_key = bytes.fromhex(match.group(1).decode("ascii"))
        salt_hex = match.group(2)
        if salt_hex:
            salt = bytes.fromhex(salt_hex.decode("ascii"))
            for target in targets_by_salt.get(salt, ()):
                if target.rel_path not in found and verify_sqlcipher4_page1(target.page1, raw_key):
                    found[target.rel_path] = raw_key
        else:
            for target in remaining_targets:
                if target.rel_path not in found and verify_sqlcipher4_page1(target.page1, raw_key):
                    found[target.rel_path] = raw_key


def scan_chunk_tier2(
    chunk: bytes,
    targets_by_salt: dict[bytes, list[DBTarget]],
    found: dict[str, bytes],
    *,
    read_mem: Callable[[int, int], bytes | None] | None = None,
    valid_ranges: list[tuple[int, int]] | None = None,
    window_bytes: int = 512,
) -> None:
    """Tier 2 scan: 8-byte aligned heap structures (`CodecContext`) near matching 16-byte DB salts."""
    for salt, targets in targets_by_salt.items():
        pending = [t for t in targets if t.rel_path not in found]
        if not pending:
            continue

        tested_keys: set[bytes] = set()
        tested_ptrs: set[int] = set()

        def _try_candidate_key(
            cand: bytes,
            _tested_keys: set[bytes] = tested_keys,
            _pending: list[DBTarget] = pending,
        ) -> bool:
            if not _has_key_entropy(cand) or cand in _tested_keys:
                return False
            _tested_keys.add(cand)
            matched_any = False
            for target in _pending:
                if target.rel_path not in found and verify_sqlcipher4_page1(target.page1, cand):
                    found[target.rel_path] = cand
                    matched_any = True
            return matched_any

        search_pos = 0
        while True:
            idx = chunk.find(salt, search_pos)
            if idx == -1:
                break
            search_pos = idx + 1

            win_start = max(0, (idx - window_bytes) & ~7)
            win_end = min(len(chunk), idx + SQLCIPHER4_SALT_SIZE + window_bytes)

            # 2A: Inline 8-byte aligned 32-byte raw keys in surrounding struct
            for off in range(win_start, win_end - 31, 8):
                if off == idx:
                    continue
                _try_candidate_key(chunk[off : off + 32])
                if all(t.rel_path in found for t in pending):
                    break

            if all(t.rel_path in found for t in pending):
                break

            # 2B: Single-hop 64-bit heap pointer dereference (e.g., CodecContext.key_ptr)
            if read_mem is not None and valid_ranges:
                ptr_start = max(0, (idx - 128) & ~7)
                ptr_end = min(len(chunk) - 7, idx + SQLCIPHER4_SALT_SIZE + 128)
                for off in range(ptr_start, ptr_end, 8):
                    ptr = struct.unpack_from("<Q", chunk, off)[0]
                    if ptr in tested_ptrs or ptr < 0x10000:
                        continue
                    if not any(r_start <= ptr <= r_end - 32 for r_start, r_end in valid_ranges):
                        continue
                    tested_ptrs.add(ptr)
                    pointed = read_mem(ptr, 99)
                    if not pointed or len(pointed) < 32:
                        continue
                    if _try_candidate_key(pointed[:32]):
                        if all(t.rel_path in found for t in pending):
                            break
                    parsed = parse_raw_key_literal(pointed)
                    if parsed and _try_candidate_key(parsed[0]):
                        if all(t.rel_path in found for t in pending):
                            break
                    if len(pointed) >= 64:
                        parsed64 = parse_raw_key_literal(pointed[:64])
                        if parsed64 and _try_candidate_key(parsed64[0]):
                            if all(t.rel_path in found for t in pending):
                                break

            if all(t.rel_path in found for t in pending):
                break


def recover_masked_keyspec(b_spec: bytes, salt: bytes) -> tuple[bytes, bytes] | None:
    """Recover `(raw_key_32b, mask_32b)` from a 99-byte `keyspec` XORed with a 32-byte cyclic mask.

    In Linux WeChat 4.1.13+, `read_ctx->keyspec` stores `x'<64hex><32hex>'` (99 bytes) masked with
    a process-wide 32-byte cyclic XOR mask `M[0..31]`. Because `keyspec[66:98]` holds the 32-char
    ASCII hex `salt` and `66 % 32 == 2`, those 32 bytes cover every position of `M[0..31]`.
    """
    if len(b_spec) < 99 or len(salt) != SQLCIPHER4_SALT_SIZE:
        return None
    for salt_hex in (salt.hex().encode("ascii"), salt.hex().upper().encode("ascii")):
        mask = bytearray(32)
        for j in range(32):
            mask[(66 + j) % 32] = b_spec[66 + j] ^ salt_hex[j]
        if (
            (b_spec[0] ^ mask[0]) != ord("x")
            or (b_spec[1] ^ mask[1]) != ord("'")
            or (b_spec[98] ^ mask[2]) != ord("'")
        ):
            continue
        decoded = bytes(b_spec[i] ^ mask[i % 32] for i in range(99))
        parsed = parse_raw_key_literal(decoded)
        if not parsed:
            continue
        raw_key, parsed_salt = parsed
        if parsed_salt is not None and parsed_salt != salt:
            continue
        return raw_key, bytes(mask)
    return None


def parse_account_dir_username_suffix(path: Path) -> tuple[str, str] | None:
    """Parse `(username, suffix4_lower)` from a WeChat 4.x `<username>_<4hex>` account directory."""
    for cand in (path, path.parent, path.parent.parent):
        name = cand.name.strip()
        if not name or name.lower() in {"db_storage", "xwechat_files", "msg", "config", "all_users"}:
            continue
        m = _ACCOUNT_DIR_SUFFIX_RE.match(name)
        if m and m.group(1):
            return m.group(1), m.group(2).lower()
    return None


def derive_v4_v2_keys_from_uin(uin: int | str, username: str) -> tuple[bytes, int]:
    """Deterministically derive WeChat 4.1.13+ V4 V2 `(aes_key_16b, xor_key_u8)` from `(uin, username)`."""
    uin_str = str(uin).strip()
    aes_key = hashlib.md5(f"{uin_str}{username}".encode()).hexdigest()[:16].encode("ascii")
    uin_u32 = int(uin_str, 10) & 0xFFFFFFFF
    xor_key = next(((uin_u32 >> (8 * s)) & 0xFF for s in range(4) if ((uin_u32 >> (8 * s)) & 0xFF) != 0), 0)
    return aes_key, xor_key


def _iter_protobuf_varint_u32s(buf: bytes) -> list[int]:
    """Extract plausible 32-bit unsigned integer values from protobuf varint fields (wire_type == 0)."""
    out: list[int] = []
    n = len(buf)
    idx = 0
    while idx < n:
        tag = buf[idx]
        idx += 1
        if (tag & 0x07) != 0 or (tag >> 3) == 0:
            continue
        val = 0
        shift = 0
        ok = False
        while idx < n and shift <= 35:
            b = buf[idx]
            idx += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                ok = True
                break
            shift += 7
        if ok and 10000 <= (val & 0xFFFFFFFF) <= 0xFFFFFFFF:
            out.append(val & 0xFFFFFFFF)
    return out


def scan_blob_v4_v2_uin_keys(
    blob: bytes,
    *,
    username: str,
    suffix_2b: bytes,
    samples: list[bytes],
    tested_uins: set[int],
    full_binary_scan: bool = False,
) -> tuple[bytes, int] | None:
    """Scan a read-only config or memory buffer for `uin` matching `md5(str(uin))[:4]` and `.dat` samples."""
    if not blob or not username or len(suffix_2b) != 2 or not samples:
        return None

    def _try_u32(raw_u: int) -> tuple[bytes, int] | None:
        u32 = raw_u & 0xFFFFFFFF
        if u32 < 10000 or u32 in tested_uins:
            return None
        tested_uins.add(u32)
        candidates_s = [str(u32)]
        if u32 >= 0x80000000:
            candidates_s.append(str(u32 - 0x100000000))
        for u_str in candidates_s:
            if hashlib.md5(u_str.encode("ascii")).digest()[:2] != suffix_2b:
                continue
            aes_key, xor_key = derive_v4_v2_keys_from_uin(u_str, username)
            if verify_v4_v2_aes_key_against_samples(samples, aes_key):
                return aes_key, xor_key
        return None

    # 1. Binary uint32 / varint fields in structs within +/-512B of `username`
    uname_b = username.encode("utf-8")
    pos = 0
    while True:
        hit_idx = blob.find(uname_b, pos)
        if hit_idx == -1:
            break
        pos = hit_idx + 1
        w_start = max(0, hit_idx - 512)
        w_end = min(len(blob), hit_idx + len(uname_b) + 512)
        win = blob[w_start:w_end]
        for off in range(0, max(0, len(win) - 3)):
            u_val = struct.unpack_from("<I", win, off)[0]
            res = _try_u32(u_val)
            if res is not None:
                return res
        for v_val in _iter_protobuf_varint_u32s(win):
            res = _try_u32(v_val)
            if res is not None:
                return res

    # 2. ASCII decimal UIN tokens anywhere in the buffer
    for m in _ASCII_UIN_RE.finditer(blob):
        try:
            parsed_int = int(m.group(0).decode("ascii"), 10)
        except ValueError:
            continue
        res = _try_u32(parsed_int)
        if res is not None:
            return res

    # 3. For small config files (`login_configv2`), also scan protobuf varints and 4-byte uint32s
    if full_binary_scan:
        for v_val in _iter_protobuf_varint_u32s(blob):
            res = _try_u32(v_val)
            if res is not None:
                return res
        for off in range(0, max(0, len(blob) - 3)):
            u_val = struct.unpack_from("<I", blob, off)[0]
            res = _try_u32(u_val)
            if res is not None:
                return res

    return None


def discover_v4_v2_dat_samples(media_root: Path, *, max_samples: int = 8) -> list[bytes]:
    """Collect up to `max_samples` distinct V4 V2 `.dat` file headers/AES payloads under `media_root`."""
    samples: list[bytes] = []
    seen_ct0: set[bytes] = set()
    root = Path(media_root)
    if not root.is_dir():
        return samples

    def _sample_priority(p: Path) -> tuple[int, str]:
        low = p.name.lower()
        is_img_hint = "_t." in low or "thumb" in low or "image" in p.as_posix().lower()
        return (0 if is_img_hint else 1, p.as_posix())

    for path in sorted(root.rglob("*.dat"), key=_sample_priority):
        if len(samples) >= max_samples:
            break
        if not path.is_file():
            continue
        try:
            with path.open("rb") as fh:
                head = fh.read(4096)
        except OSError:
            continue
        if len(head) < V4_HEADER_SIZE + 16 or head[:6] != V4_MAGIC_V2:
            continue
        aes_size, _xor_size = struct.unpack_from("<II", head, 6)
        if aes_size < 4:
            continue
        ct0 = head[V4_HEADER_SIZE : V4_HEADER_SIZE + 16]
        if ct0 in seen_ct0:
            continue
        seen_ct0.add(ct0)
        samples.append(head)
    return samples


def verify_v4_v2_aes_key_against_samples(samples: list[bytes], aes_key: bytes) -> bool:
    """Verify a candidate 16-byte V4 V2 AES key across discovered `.dat` samples without `samples[0]` veto."""
    if not samples or len(aes_key) != 16:
        return False
    matches = sum(1 for sample in samples if verify_v4_v2_aes_key(sample, aes_key))
    if matches <= 0:
        return False
    if len(samples) <= 2:
        return matches >= 1
    return matches >= max(1, len(samples) // 2)


def scan_chunk_v4_v2_aes_key(
    chunk: bytes,
    samples: list[bytes],
    *,
    seen: set[bytes] | None = None,
) -> bytes | None:
    """Scan a memory chunk for WeChat 4.x V4 V2 16-byte AES-128-ECB keys verified against `.dat` samples."""
    if not samples or len(chunk) < 16:
        return None
    tested = seen if seen is not None else set()

    def _try(cand: bytes) -> bytes | None:
        if len(cand) != 16 or cand in tested:
            return None
        tested.add(cand)
        if verify_v4_v2_aes_key_against_samples(samples, cand):
            return cand
        return None

    # 1. 32-char ASCII hex strings (standard WeChat 4.x V2 key: hex32[:16] ASCII, plus raw bytes fallback)
    for m in _HEX32_TOKEN_RE.finditer(chunk):
        raw32 = m.group(0)
        if len(set(raw32)) < 5:
            continue
        prefix16 = raw32[:16]
        hit = _try(prefix16)
        if hit is not None:
            return hit
        lower16 = prefix16.lower()
        if lower16 != prefix16:
            hit = _try(lower16)
            if hit is not None:
                return hit
        try:
            raw16 = bytes.fromhex(raw32.decode("ascii"))
        except ValueError:
            continue
        if len(set(raw16)) >= 5:
            hit = _try(raw16)
            if hit is not None:
                return hit

    # 2. Standalone 16-char lowercase ASCII hex strings (e.g. `cfcd208495d565ef` style)
    for m in _HEX16_LOWER_TOKEN_RE.finditer(chunk):
        raw16 = m.group(0)
        if len(set(raw16)) < 5:
            continue
        hit = _try(raw16)
        if hit is not None:
            return hit

    return None


_COLD_DB_BACKOFF_LOCK = threading.Lock()
# Keyed by resolved db_storage_dir -> {rel_path: (pid, mtime_ns, wal_mtime_ns, attempts, next_try_monotonic)}
_COLD_DB_BACKOFF_BY_ROOT: dict[str, dict[str, tuple[int, int, int, int, float]]] = {}


class KeyExtractor:
    """Read-only SQLCipher 4 & V4 V2 `.dat` AES key extractor scanning `/proc/<pid>/mem`."""

    def __init__(
        self,
        db_storage_dir: Path,
        keys_cache_path: Path,
        *,
        dat_aes_cache_path: Path | None = None,
        proc_root: Path = Path("/proc"),
        chunk_size: int = 4 * 1024 * 1024,
        chunk_overlap: int = 512,
        cold_db_base_backoff_s: float = 15.0,
        cold_db_max_backoff_s: float = 600.0,
        use_shared_backoff: bool = True,
    ) -> None:
        self.db_storage_dir = Path(db_storage_dir)
        self.keys_cache_path = Path(keys_cache_path)
        self.dat_aes_cache_path = (
            Path(dat_aes_cache_path)
            if dat_aes_cache_path is not None
            else self.keys_cache_path.with_name("dat_aes_key.json")
        )
        self.proc_root = Path(proc_root)
        self.chunk_size = max(65536, int(chunk_size))
        self.chunk_overlap = max(128, int(chunk_overlap))
        self.cold_db_base_backoff_s = max(0.0, float(cold_db_base_backoff_s))
        self.cold_db_max_backoff_s = max(self.cold_db_base_backoff_s, float(cold_db_max_backoff_s))
        if use_shared_backoff:
            root_key = str(self.db_storage_dir.resolve())
            with _COLD_DB_BACKOFF_LOCK:
                self._cold_db_backoff = _COLD_DB_BACKOFF_BY_ROOT.setdefault(root_key, {})
        else:
            self._cold_db_backoff = {}

    def clear_cold_db_backoff(self) -> None:
        """Reset cold-DB memory-scan backoff entries for this storage directory."""
        with _COLD_DB_BACKOFF_LOCK:
            self._cold_db_backoff.clear()

    @staticmethod
    def _target_mtimes(target: DBTarget) -> tuple[int, int]:
        try:
            db_mtime_ns = target.full_path.stat().st_mtime_ns
        except OSError:
            db_mtime_ns = 0
        wal_path = Path(f"{target.full_path}-wal")
        try:
            wal_mtime_ns = wal_path.stat().st_mtime_ns
        except OSError:
            wal_mtime_ns = 0
        return db_mtime_ns, wal_mtime_ns

    def discover_encrypted_dbs(self) -> list[DBTarget]:
        """Discover all encrypted SQLCipher 4 `.db` files under `db_storage_dir`."""
        targets: list[DBTarget] = []
        if not self.db_storage_dir.exists():
            return targets

        for path in sorted(self.db_storage_dir.rglob("*.db")):
            if not path.is_file():
                continue
            try:
                with path.open("rb") as fh:
                    page1 = fh.read(SQLCIPHER4_PAGE_SIZE)
            except OSError as exc:
                logger.debug("Skipping unreadable DB %s: %s", path, exc)
                continue
            if len(page1) < SQLCIPHER4_PAGE_SIZE:
                continue
            if page1[: len(SQLITE_HEADER_MAGIC)] == SQLITE_HEADER_MAGIC:
                continue
            rel = path.relative_to(self.db_storage_dir).as_posix()
            targets.append(
                DBTarget(
                    rel_path=rel,
                    full_path=path,
                    salt=page1[:SQLCIPHER4_SALT_SIZE],
                    page1=page1,
                )
            )
        return targets

    def load_cached_keys(self) -> dict[str, str]:
        """Load persisted `{db_rel_path: hex64_raw_key}` dictionary from `keys_cache_path`."""
        if not self.keys_cache_path.exists():
            return {}
        try:
            raw = json.loads(self.keys_cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load keys cache %s: %s", self.keys_cache_path, exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, str] = {}
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, str) and len(v) == 64:
                try:
                    bytes.fromhex(v)
                except ValueError:
                    continue
                out[k.replace("\\", "/")] = v.lower()
        return out

    def save_cached_keys(self, keys: dict[str, str]) -> None:
        """Atomically persist keys JSON to `keys_cache_path` with `0o600` permissions."""
        self.keys_cache_path.parent.mkdir(parents=True, exist_ok=True)
        normalized = {k.replace("\\", "/"): v.lower() for k, v in sorted(keys.items())}
        payload = json.dumps(normalized, indent=2, sort_keys=True) + "\n"

        fd, tmp_name = tempfile.mkstemp(
            prefix=".db_keys.",
            suffix=".tmp",
            dir=str(self.keys_cache_path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name == "posix":
                os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
            os.replace(tmp_path, self.keys_cache_path)
            if os.name == "posix":
                os.chmod(self.keys_cache_path, stat.S_IRUSR | stat.S_IWUSR)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def load_cached_dat_keys(self) -> tuple[bytes | None, int | None]:
        """Load persisted `(v4_v2_aes_key, optional_v4_v2_xor_key)` from `dat_aes_cache_path`."""
        if not self.dat_aes_cache_path.exists():
            return None, None
        try:
            raw = json.loads(self.dat_aes_cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load .dat AES key cache %s: %s", self.dat_aes_cache_path, exc)
            return None, None
        if not isinstance(raw, dict):
            return None, None
        val = raw.get("v4_v2_aes_key")
        aes_key = parse_v4_aes_key(val) if isinstance(val, str) else None
        raw_xor = raw.get("v4_v2_xor_key")
        xor_key: int | None = None
        if isinstance(raw_xor, int) and not isinstance(raw_xor, bool):
            xor_key = raw_xor & 0xFF
        elif isinstance(raw_xor, str) and raw_xor.strip():
            try:
                xor_key = int(raw_xor.strip(), 0) & 0xFF
            except ValueError:
                xor_key = None
        return aes_key, xor_key

    def load_cached_dat_aes_key(self) -> bytes | None:
        """Load persisted 16-byte V4 V2 `.dat` AES-128-ECB key from `dat_aes_cache_path`."""
        aes_key, _xor_key = self.load_cached_dat_keys()
        return aes_key

    def save_cached_dat_keys(self, aes_key: bytes, xor_key: int | None = None) -> None:
        """Atomically persist V4 V2 `.dat` AES key (and optional XOR tail byte) with `0o600` permissions."""
        if len(aes_key) != 16:
            raise ValueError(f"Expected 16-byte .dat AES key, got {len(aes_key)}")
        self.dat_aes_cache_path.parent.mkdir(parents=True, exist_ok=True)
        record: dict[str, str | int] = {"v4_v2_aes_key": aes_key.hex()}
        if xor_key is not None:
            record["v4_v2_xor_key"] = int(xor_key) & 0xFF
        payload = json.dumps(record, indent=2, sort_keys=True) + "\n"

        fd, tmp_name = tempfile.mkstemp(
            prefix=".dat_aes_key.",
            suffix=".tmp",
            dir=str(self.dat_aes_cache_path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name == "posix":
                os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
            os.replace(tmp_path, self.dat_aes_cache_path)
            if os.name == "posix":
                os.chmod(self.dat_aes_cache_path, stat.S_IRUSR | stat.S_IWUSR)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def save_cached_dat_aes_key(self, aes_key: bytes) -> None:
        """Atomically persist 16-byte V4 V2 `.dat` AES key to `dat_aes_cache_path` with `0o600` permissions."""
        _, existing_xor = self.load_cached_dat_keys()
        self.save_cached_dat_keys(aes_key, xor_key=existing_xor)

    def _try_derive_dat_keys_from_disk_configs(
        self,
        *,
        acct_root: Path,
        username: str,
        suffix_2b: bytes,
        samples: list[bytes],
        tested_uins: set[int],
    ) -> tuple[bytes, int] | None:
        config_dirs = [
            acct_root / "config",
            acct_root.parent / "all_users" / "config",
            acct_root.parent / "config",
        ]
        candidate_files: list[Path] = []
        seen_files: set[Path] = set()
        for cdir in config_dirs:
            if not cdir.is_dir():
                continue
            try:
                entries = sorted(
                    cdir.rglob("*"),
                    key=lambda p: (0 if "login_config" in p.name.lower() else 1, p.as_posix()),
                )
            except OSError:
                continue
            for p in entries:
                if p in seen_files or not p.is_file():
                    continue
                try:
                    sz = p.stat().st_size
                except OSError:
                    continue
                if 0 < sz <= 512 * 1024:
                    seen_files.add(p)
                    candidate_files.append(p)

        for cfg_file in candidate_files[:24]:
            try:
                blob = cfg_file.read_bytes()
            except OSError:
                continue
            hit = scan_blob_v4_v2_uin_keys(
                blob,
                username=username,
                suffix_2b=suffix_2b,
                samples=samples,
                tested_uins=tested_uins,
                full_binary_scan=(len(blob) <= 128 * 1024),
            )
            if hit is not None:
                return hit
        return None

    def extract_dat_aes_key_for_pid(
        self,
        pid: int,
        *,
        media_root: Path | None = None,
    ) -> bytes | None:
        """Extract V4 V2 `.dat` 16-byte AES-128-ECB key (and XOR tail key) read-only.

        Order:
        1. `WECHAT_DAT_AES_KEY` env override
        2. Validated `dat_aes_cache_path` cache
        3. Deterministic `(uin, username)` derivation from `<acct_dir>/config/*` (`md5(str(uin))[:4] == suffix4`)
        4. Read-only `/proc/<pid>/mem` scan combining `(uin, username)` derivation and hex token scan
        """
        env_key = parse_v4_aes_key(os.environ.get("WECHAT_DAT_AES_KEY", ""))
        if env_key is not None:
            return env_key

        scan_root = Path(media_root) if media_root is not None else self.db_storage_dir.parent
        samples = discover_v4_v2_dat_samples(scan_root)

        cached, cached_xor = self.load_cached_dat_keys()
        if cached is not None:
            if not samples or verify_v4_v2_aes_key_against_samples(samples, cached):
                return cached

        if not samples:
            return None

        acct_info = parse_account_dir_username_suffix(scan_root) or parse_account_dir_username_suffix(
            self.db_storage_dir.parent
        )
        tested_uins: set[int] = set()
        username = ""
        suffix_2b = b""
        if acct_info is not None:
            username, suffix4 = acct_info
            suffix_2b = bytes.fromhex(suffix4)
            disk_hit = self._try_derive_dat_keys_from_disk_configs(
                acct_root=scan_root,
                username=username,
                suffix_2b=suffix_2b,
                samples=samples,
                tested_uins=tested_uins,
            )
            if disk_hit is not None:
                found_aes, found_xor = disk_hit
                if found_aes != cached or found_xor != cached_xor:
                    self.save_cached_dat_keys(found_aes, xor_key=found_xor)
                return found_aes

        maps_path = self.proc_root / str(pid) / "maps"
        mem_path = self.proc_root / str(pid) / "mem"
        if not maps_path.exists() or not mem_path.exists():
            return None

        maps_fd = os.open(str(maps_path), os.O_RDONLY)
        try:
            with os.fdopen(maps_fd, "r", encoding="utf-8", errors="replace") as fh:
                regions = [r for r in parse_proc_maps(fh.read()) if r.is_candidate()]
        except Exception:
            try:
                os.close(maps_fd)
            except OSError:
                pass
            raise

        if not regions:
            return None

        open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        mem_fd = os.open(str(mem_path), open_flags)
        seen: set[bytes] = set()
        found: bytes | None = None
        found_xor: int | None = None
        try:
            for region in regions:
                for chunk in self._iter_region_chunks(mem_fd, region):
                    if username and len(suffix_2b) == 2:
                        uin_hit = scan_blob_v4_v2_uin_keys(
                            chunk,
                            username=username,
                            suffix_2b=suffix_2b,
                            samples=samples,
                            tested_uins=tested_uins,
                            full_binary_scan=False,
                        )
                        if uin_hit is not None:
                            found, found_xor = uin_hit
                            break
                    found = scan_chunk_v4_v2_aes_key(chunk, samples, seen=seen)
                    if found is not None:
                        break
                if found is not None:
                    break
        finally:
            os.close(mem_fd)

        if found is not None and (found != cached or (found_xor is not None and found_xor != cached_xor)):
            self.save_cached_dat_keys(found, xor_key=found_xor)
        return found

    def extract_for_pid(self, pid: int, *, ignore_backoff: bool = False) -> dict[str, str]:
        """Extract SQLCipher 4 raw keys for all encrypted DBs from `/proc/<pid>/mem` (read-only).

        Returns `{db_rel_path: hex64_raw_key}` and atomically persists valid keys to `keys_cache_path`.
        Tracks cold unkeyed DBs `(pid, mtime_ns, wal_mtime_ns, attempts, next_try_monotonic)` so
        unopened `.db` files on disk do not trigger repeated full `/proc/<pid>/mem` passes every tick.
        """
        targets = self.discover_encrypted_dbs()
        if not targets:
            return self.load_cached_keys()

        cached = self.load_cached_keys()
        found_bytes: dict[str, bytes] = {}

        # First validate any cached keys against current DB Page 1 HMAC
        for target in targets:
            hex_key = cached.get(target.rel_path)
            if not hex_key:
                continue
            cand = bytes.fromhex(hex_key)
            if verify_sqlcipher4_page1(target.page1, cand):
                found_bytes[target.rel_path] = cand
                with _COLD_DB_BACKOFF_LOCK:
                    self._cold_db_backoff.pop(target.rel_path, None)

        missing = [t for t in targets if t.rel_path not in found_bytes]
        if missing:
            now = time.monotonic()
            target_mtimes = {t.rel_path: self._target_mtimes(t) for t in missing}
            eligible: list[DBTarget] = []
            with _COLD_DB_BACKOFF_LOCK:
                for target in missing:
                    if ignore_backoff or self.cold_db_base_backoff_s <= 0.0:
                        eligible.append(target)
                        continue
                    entry = self._cold_db_backoff.get(target.rel_path)
                    cur_mtime, cur_wal_mtime = target_mtimes[target.rel_path]
                    if entry is None:
                        eligible.append(target)
                    else:
                        rec_pid, rec_mtime, rec_wal_mtime, _attempts, next_try = entry
                        if (
                            rec_pid != pid
                            or rec_mtime != cur_mtime
                            or rec_wal_mtime != cur_wal_mtime
                            or now >= next_try
                        ):
                            eligible.append(target)

            if eligible:
                self._scan_proc_memory(pid, eligible, found_bytes)
                after_now = time.monotonic()
                with _COLD_DB_BACKOFF_LOCK:
                    for target in eligible:
                        if target.rel_path in found_bytes:
                            self._cold_db_backoff.pop(target.rel_path, None)
                        elif self.cold_db_base_backoff_s > 0.0:
                            cur_mtime, cur_wal_mtime = target_mtimes[target.rel_path]
                            prev = self._cold_db_backoff.get(target.rel_path)
                            if (
                                prev is not None
                                and prev[0] == pid
                                and prev[1] == cur_mtime
                                and prev[2] == cur_wal_mtime
                            ):
                                attempts = prev[3] + 1
                            else:
                                attempts = 1
                            delay = min(
                                self.cold_db_max_backoff_s,
                                self.cold_db_base_backoff_s * (2 ** (attempts - 1)),
                            )
                            self._cold_db_backoff[target.rel_path] = (
                                pid,
                                cur_mtime,
                                cur_wal_mtime,
                                attempts,
                                after_now + delay,
                            )

        result = {k: v.hex() for k, v in found_bytes.items()}
        if result:
            normalized_result = {k.replace("\\", "/"): v.lower() for k, v in result.items()}
            if normalized_result != cached:
                self.save_cached_keys(result)
        return result

    def _scan_proc_memory(
        self,
        pid: int,
        targets: list[DBTarget],
        found_bytes: dict[str, bytes],
    ) -> None:
        maps_path = self.proc_root / str(pid) / "maps"
        mem_path = self.proc_root / str(pid) / "mem"

        maps_fd = os.open(str(maps_path), os.O_RDONLY)
        try:
            with os.fdopen(maps_fd, "r", encoding="utf-8", errors="replace") as fh:
                regions = [r for r in parse_proc_maps(fh.read()) if r.is_candidate()]
        except Exception:
            try:
                os.close(maps_fd)
            except OSError:
                pass
            raise

        targets_by_salt: dict[bytes, list[DBTarget]] = {}
        for target in targets:
            if target.rel_path not in found_bytes:
                targets_by_salt.setdefault(target.salt, []).append(target)

        if not targets_by_salt or not regions:
            return

        target_rels = {t.rel_path for t in targets}

        def _all_found() -> bool:
            return target_rels.issubset(found_bytes)

        valid_ranges = [(r.start, r.end) for r in regions]
        open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        mem_fd = os.open(str(mem_path), open_flags)
        try:
            def _read_at(addr: int, size: int) -> bytes | None:
                try:
                    os.lseek(mem_fd, addr, os.SEEK_SET)
                    return os.read(mem_fd, size)
                except OSError:
                    return None

            # Pass 1: Tier 1 across all candidate regions (fast literal / Salt-XOR scan)
            for region in regions:
                if _all_found():
                    break
                for chunk in self._iter_region_chunks(mem_fd, region):
                    scan_chunk_tier1(chunk, targets_by_salt, found_bytes)
                    if _all_found():
                        break

            # Pass 2: Tier 2 (CodecContext struct / pointer scan around 16-byte DB salt)
            if not _all_found():
                for region in regions:
                    if _all_found():
                        break
                    for chunk in self._iter_region_chunks(mem_fd, region):
                        scan_chunk_tier2(
                            chunk,
                            targets_by_salt,
                            found_bytes,
                            read_mem=_read_at,
                            valid_ranges=valid_ranges,
                        )
                        if _all_found():
                            break

            # Pass 3: Tier 3 (WeChat 4.1.13+ separate heap kdf_salt/hmac_kdf_salt ->
            # codec_ctx -> read_ctx/write_ctx -> 32-byte cyclic XOR masked keyspec/key)
            if not _all_found():
                self._scan_regions_tier3(
                    mem_fd,
                    regions,
                    targets,
                    targets_by_salt,
                    found_bytes,
                    read_mem=_read_at,
                    valid_ranges=valid_ranges,
                )
        finally:
            os.close(mem_fd)

    def _scan_regions_tier3(
        self,
        mem_fd: int,
        regions: list[MemoryRegion],
        targets: list[DBTarget],
        targets_by_salt: dict[bytes, list[DBTarget]],
        found_bytes: dict[str, bytes],
        *,
        read_mem: Callable[[int, int], bytes | None],
        valid_ranges: list[tuple[int, int]],
    ) -> None:
        unfound_salts = {
            salt: [t for t in ts if t.rel_path not in found_bytes]
            for salt, ts in targets_by_salt.items()
        }
        unfound_salts = {s: ts for s, ts in unfound_salts.items() if ts}
        if not unfound_salts or not valid_ranges:
            return

        sorted_ranges = sorted(valid_ranges)
        range_starts = [r[0] for r in sorted_ranges]

        def _is_valid_ptr(ptr: int, min_size: int) -> bool:
            if ptr < 0x10000:
                return False
            idx = bisect.bisect_right(range_starts, ptr) - 1
            if idx < 0:
                return False
            r_start, r_end = sorted_ranges[idx]
            return r_start <= ptr <= r_end - min_size

        hmac_salts = {
            salt: bytes(b ^ SQLCIPHER4_MAC_SALT_MASK for b in salt)
            for salt in unfound_salts
        }
        salt_addrs: dict[bytes, set[int]] = {salt: set() for salt in unfound_salts}
        hmac_addrs: dict[bytes, set[int]] = {salt: set() for salt in unfound_salts}
        max_addrs_per_salt = 512

        # Pass 3A: collect virtual addresses of kdf_salt and hmac_kdf_salt across all regions
        for region in regions:
            for base_addr, chunk in self._iter_region_chunks_with_addr(mem_fd, region):
                for salt, h_salt in hmac_salts.items():
                    s_set = salt_addrs[salt]
                    if len(s_set) < max_addrs_per_salt:
                        pos = 0
                        while len(s_set) < max_addrs_per_salt:
                            idx = chunk.find(salt, pos)
                            if idx == -1:
                                break
                            s_set.add(base_addr + idx)
                            pos = idx + 1
                    h_set = hmac_addrs[salt]
                    if len(h_set) < max_addrs_per_salt:
                        pos = 0
                        while len(h_set) < max_addrs_per_salt:
                            idx = chunk.find(h_salt, pos)
                            if idx == -1:
                                break
                            h_set.add(base_addr + idx)
                            pos = idx + 1

        # Build pointer-pair search tables choosing the smaller address set per salt
        search_by_salt_ptr: dict[bytes, list[tuple[bytes, set[int]]]] = {}
        search_by_hmac_ptr: dict[bytes, list[tuple[bytes, set[int]]]] = {}
        for salt in unfound_salts:
            s_set = salt_addrs[salt]
            h_set = hmac_addrs[salt]
            if not s_set or not h_set:
                continue
            if len(s_set) <= len(h_set):
                for s_addr in s_set:
                    search_by_salt_ptr.setdefault(struct.pack("<Q", s_addr), []).append((salt, h_set))
            else:
                for h_addr in h_set:
                    search_by_hmac_ptr.setdefault(struct.pack("<Q", h_addr), []).append((salt, s_set))

        if not search_by_salt_ptr and not search_by_hmac_ptr:
            return

        process_mask: bytes | None = None
        pending_key_ptrs: dict[bytes, set[int]] = {}
        tested_cctx_ptrs: set[int] = set()

        def _has_pending(salt: bytes) -> bool:
            return any(t.rel_path not in found_bytes for t in unfound_salts[salt])

        def _try_key(salt: bytes, cand: bytes) -> bool:
            if not _has_key_entropy(cand):
                return False
            matched = False
            for target in unfound_salts[salt]:
                if target.rel_path not in found_bytes and verify_sqlcipher4_page1(target.page1, cand):
                    found_bytes[target.rel_path] = cand
                    matched = True
            return matched

        def _flush_pending_with_mask(mask: bytes) -> None:
            for p_salt, ptrs in list(pending_key_ptrs.items()):
                if not _has_pending(p_salt):
                    pending_key_ptrs.pop(p_salt, None)
                    continue
                for k_ptr in list(ptrs):
                    raw_buf = read_mem(k_ptr, 32)
                    if not raw_buf or len(raw_buf) < 32:
                        continue
                    unmasked = bytes(raw_buf[i] ^ mask[i] for i in range(32))
                    if _try_key(p_salt, unmasked) and not _has_pending(p_salt):
                        pending_key_ptrs.pop(p_salt, None)
                        break

        def _inspect_codec_ctx(salt: bytes, ctx_addr: int, chunk: bytes, ctx_off: int) -> None:
            nonlocal process_mask
            if not _has_pending(salt):
                return
            if 0 <= ctx_off and ctx_off + 48 <= len(chunk):
                ctx_bytes = chunk[ctx_off : ctx_off + 48]
            else:
                ctx_bytes = read_mem(ctx_addr, 48) or b""
            if len(ctx_bytes) < 48:
                return

            read_ctx_ptr, write_ctx_ptr = struct.unpack_from("<QQ", ctx_bytes, 32)
            for cctx_ptr in (read_ctx_ptr, write_ctx_ptr):
                if not _has_pending(salt):
                    break
                if cctx_ptr in tested_cctx_ptrs or not _is_valid_ptr(cctx_ptr, 40):
                    continue
                tested_cctx_ptrs.add(cctx_ptr)

                cctx = read_mem(cctx_ptr, 48)
                if not cctx or len(cctx) < 40:
                    continue
                key_ptr = struct.unpack_from("<Q", cctx, 8)[0]
                keyspec_ptr = struct.unpack_from("<Q", cctx, 32)[0]

                if _is_valid_ptr(keyspec_ptr, 99):
                    b_spec = read_mem(keyspec_ptr, 99)
                    if b_spec and len(b_spec) == 99:
                        recovered = recover_masked_keyspec(b_spec, salt)
                        if recovered is not None:
                            raw_key, mask = recovered
                            if _try_key(salt, raw_key):
                                if process_mask is None:
                                    process_mask = mask
                                    _flush_pending_with_mask(process_mask)

                if _has_pending(salt) and _is_valid_ptr(key_ptr, 32):
                    if process_mask is not None:
                        raw_buf = read_mem(key_ptr, 32)
                        if raw_buf and len(raw_buf) == 32:
                            unmasked = bytes(raw_buf[i] ^ process_mask[i] for i in range(32))
                            if not _try_key(salt, unmasked):
                                _try_key(salt, raw_buf)
                    else:
                        pending_key_ptrs.setdefault(salt, set()).add(key_ptr)

        target_rels = {t.rel_path for t in targets}

        def _all_found() -> bool:
            return target_rels.issubset(found_bytes)

        # Pass 3B: locate codec_ctx holding (kdf_salt*, hmac_kdf_salt*) and recover keys
        for region in regions:
            if _all_found():
                break
            for base_addr, chunk in self._iter_region_chunks_with_addr(mem_fd, region):
                if _all_found():
                    break
                chunk_len = len(chunk)
                for needle, entries in search_by_salt_ptr.items():
                    active = [(s, hs) for s, hs in entries if _has_pending(s)]
                    if not active:
                        continue
                    pos = 0
                    while True:
                        idx = chunk.find(needle, pos)
                        if idx == -1:
                            break
                        pos = idx + 1
                        if idx + 16 > chunk_len:
                            continue
                        next_ptr = struct.unpack_from("<Q", chunk, idx + 8)[0]
                        for s, h_set in active:
                            if next_ptr in h_set:
                                _inspect_codec_ctx(s, base_addr + idx, chunk, idx)

                for needle, entries in search_by_hmac_ptr.items():
                    active = [(s, ss) for s, ss in entries if _has_pending(s)]
                    if not active:
                        continue
                    pos = 0
                    while True:
                        idx = chunk.find(needle, pos)
                        if idx == -1:
                            break
                        pos = idx + 1
                        if idx < 8:
                            continue
                        prev_ptr = struct.unpack_from("<Q", chunk, idx - 8)[0]
                        for s, s_set in active:
                            if prev_ptr in s_set:
                                _inspect_codec_ctx(s, base_addr + idx - 8, chunk, idx - 8)

        if process_mask is not None and pending_key_ptrs and not _all_found():
            _flush_pending_with_mask(process_mask)

    def _iter_region_chunks_with_addr(self, mem_fd: int, region: MemoryRegion):
        pos = region.start
        step = self.chunk_size
        overlap = self.chunk_overlap
        while pos < region.end:
            read_len = min(step + overlap, region.end - pos)
            try:
                os.lseek(mem_fd, pos, os.SEEK_SET)
                data = os.read(mem_fd, read_len)
            except OSError:
                break
            if not data:
                break
            yield pos, data
            if pos + len(data) >= region.end:
                break
            pos += step

    def _iter_region_chunks(self, mem_fd: int, region: MemoryRegion):
        for _, data in self._iter_region_chunks_with_addr(mem_fd, region):
            yield data
