"""Zero-injection read-only SQLCipher 4 key extraction from /proc/<pid>/mem.

Anti-Goal Invariant:
- Strictly read-only (`os.O_RDONLY`) access to `/proc/<pid>/maps` and `/proc/<pid>/mem`.
- NEVER calls `ptrace`, NEVER writes to target memory, NEVER uses GDB, Frida, or `LD_PRELOAD`.

Two-tier recovery:
- Tier 1: Scans readable heap/anonymous regions for 99-byte Salt-XOR obfuscated
  `x'<64-hex><32-hex>'` SQLCipher raw-key literals and plaintext `x'<64-hex>[<32-hex>]'` literals.
- Tier 2: Scans 8-byte aligned heap structures (`CodecContext` / key buffers) around matching
  16-byte DB salts (both inline 32-byte keys and single-hop heap pointers).

All candidates are cryptographically verified against Page 1 using the exact
SQLCipher v4 (`page_size=4096`, `hmac_kdf_iter=2`, `HMAC-SHA512`) specification.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import stat
import struct
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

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


class KeyExtractor:
    """Read-only SQLCipher 4 key extractor scanning `/proc/<pid>/mem`."""

    def __init__(
        self,
        db_storage_dir: Path,
        keys_cache_path: Path,
        *,
        proc_root: Path = Path("/proc"),
        chunk_size: int = 4 * 1024 * 1024,
        chunk_overlap: int = 512,
    ) -> None:
        self.db_storage_dir = Path(db_storage_dir)
        self.keys_cache_path = Path(keys_cache_path)
        self.proc_root = Path(proc_root)
        self.chunk_size = max(65536, int(chunk_size))
        self.chunk_overlap = max(128, int(chunk_overlap))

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

    def extract_for_pid(self, pid: int) -> dict[str, str]:
        """Extract SQLCipher 4 raw keys for all encrypted DBs from `/proc/<pid>/mem` (read-only).

        Returns `{db_rel_path: hex64_raw_key}` and atomically persists valid keys to `keys_cache_path`.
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

        if len(found_bytes) < len(targets):
            self._scan_proc_memory(pid, targets, found_bytes)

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
                if len(found_bytes) >= len(targets):
                    break
                for chunk in self._iter_region_chunks(mem_fd, region):
                    scan_chunk_tier1(chunk, targets_by_salt, found_bytes)
                    if len(found_bytes) >= len(targets):
                        break

            # Pass 2: Tier 2 (CodecContext struct / pointer scan around 16-byte DB salt)
            if len(found_bytes) < len(targets):
                for region in regions:
                    if len(found_bytes) >= len(targets):
                        break
                    for chunk in self._iter_region_chunks(mem_fd, region):
                        scan_chunk_tier2(
                            chunk,
                            targets_by_salt,
                            found_bytes,
                            read_mem=_read_at,
                            valid_ranges=valid_ranges,
                        )
                        if len(found_bytes) >= len(targets):
                            break
        finally:
            os.close(mem_fd)

    def _iter_region_chunks(self, mem_fd: int, region: MemoryRegion):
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
            yield data
            if pos + len(data) >= region.end:
                break
            pos += step
