"""Read-only SQLCipher 4 connection pool and WCDB Zstd decompression.

Supports:
- Pure-Python SQLCipher v4 (`page_size=4096`, `AES-256-CBC`, `HMAC-SHA512`, `reserve=80`)
  page-by-page decryption with `.db-wal` frame overlay so encrypted databases can be queried
  identically on Windows and Linux without native extensions.
- Optional native `sqlcipher3` module when installed in a Linux container.
- Plain unencrypted SQLite files (header `"SQLite format 3\\x00"`) for tests and unencrypted DBs.
- WCDB Zstd field decompression (`0xFD2FB528` magic).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import sqlite3
import struct
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import zstandard
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from wechat_box.key_extractor import (
    SQLCIPHER4_HMAC_SIZE,
    SQLCIPHER4_PAGE_SIZE,
    SQLCIPHER4_RESERVE_SIZE,
    SQLCIPHER4_SALT_SIZE,
    SQLITE_HEADER_MAGIC,
    derive_sqlcipher4_hmac_key,
)

logger = logging.getLogger(__name__)

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"  # little-endian 0xFD2FB528
WAL_MAGIC_LE = 0x377F0682
WAL_MAGIC_BE = 0x377F0683
WAL_HEADER_SIZE = 32
WAL_FRAME_HEADER_SIZE = 24

_ZSTD_DECOMPRESSOR = zstandard.ZstdDecompressor()

try:
    import sqlcipher3  # type: ignore[import-not-found]
except ImportError:
    sqlcipher3 = None  # type: ignore[assignment]


class SQLCipherDecryptionError(ValueError):
    """Raised when SQLCipher 4 HMAC verification or AES decryption fails."""


def decompress_wcdb_bytes(blob: bytes | bytearray | memoryview | str | None) -> bytes | None:
    """Decompress a WCDB binary column if it begins with Zstd magic `0xFD2FB528`, always returning `bytes`."""
    if blob is None:
        return None
    if isinstance(blob, str):
        return blob.encode("utf-8")
    raw = bytes(blob)
    if not raw.startswith(ZSTD_MAGIC):
        return raw

    try:
        return _ZSTD_DECOMPRESSOR.decompress(raw, max_output_size=32 * 1024 * 1024)
    except zstandard.ZstdError:
        chunks: list[bytes] = []
        with _ZSTD_DECOMPRESSOR.stream_reader(raw) as reader:
            while True:
                part = reader.read(65536)
                if not part:
                    break
                chunks.append(part)
        return b"".join(chunks)


def decompress_wcdb_field(blob: bytes | bytearray | memoryview | str | None) -> bytes | str | None:
    """Decompress a WCDB column value if it begins with Zstd magic `0xFD2FB528`.

    Returns UTF-8 `str` when the decompressed payload is valid text (no NUL bytes),
    otherwise returns raw `bytes`. Non-Zstd values are returned untouched.
    """
    if blob is None or isinstance(blob, str):
        return blob
    raw = bytes(blob)
    if not raw.startswith(ZSTD_MAGIC):
        return raw

    try:
        decompressed = _ZSTD_DECOMPRESSOR.decompress(raw, max_output_size=32 * 1024 * 1024)
    except zstandard.ZstdError:
        # Handle frames without content-size header via streaming reader
        chunks: list[bytes] = []
        with _ZSTD_DECOMPRESSOR.stream_reader(raw) as reader:
            while True:
                part = reader.read(65536)
                if not part:
                    break
                chunks.append(part)
        decompressed = b"".join(chunks)

    if b"\x00" not in decompressed:
        try:
            return decompressed.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return decompressed


def _decrypt_sqlcipher4_page(
    page: bytes,
    pgno: int,
    raw_key_32b: bytes,
    mac_key: bytes,
    page_size: int = SQLCIPHER4_PAGE_SIZE,
) -> bytes:
    if len(page) != page_size:
        raise SQLCipherDecryptionError(
            f"Page {pgno} has length {len(page)}, expected {page_size}"
        )

    reserve_offset = page_size - SQLCIPHER4_RESERVE_SIZE
    mac_offset = page_size - SQLCIPHER4_HMAC_SIZE
    payload_start = SQLCIPHER4_SALT_SIZE if pgno == 1 else 0

    mac_input = page[payload_start:mac_offset] + struct.pack("<I", pgno)
    expected_mac = hmac.new(mac_key, mac_input, hashlib.sha512).digest()
    stored_mac = page[mac_offset:page_size]
    if not hmac.compare_digest(expected_mac, stored_mac):
        raise SQLCipherDecryptionError(f"HMAC-SHA512 mismatch on page {pgno}")

    iv = page[reserve_offset:mac_offset]
    ciphertext = page[payload_start:reserve_offset]

    cipher = Cipher(algorithms.AES(raw_key_32b), modes.CBC(iv))
    decryptor = cipher.decryptor()
    plaintext = decryptor.update(ciphertext) + decryptor.finalize()

    prefix = SQLITE_HEADER_MAGIC if pgno == 1 else b""
    return prefix + plaintext + (b"\x00" * SQLCIPHER4_RESERVE_SIZE)


def _apply_sqlcipher4_wal(
    pages: list[bytes],
    wal_bytes: bytes,
    raw_key_32b: bytes,
    mac_key: bytes,
    page_size: int,
) -> list[bytes]:
    if len(wal_bytes) < WAL_HEADER_SIZE:
        return pages
    magic, _fmt, wal_page_size, _ckpt, wal_salt1, wal_salt2, _csum1, _csum2 = struct.unpack_from(
        ">IIIIIIII", wal_bytes, 0
    )
    if magic not in (WAL_MAGIC_LE, WAL_MAGIC_BE) or wal_page_size != page_size:
        return pages

    frame_size = WAL_FRAME_HEADER_SIZE + page_size
    offset = WAL_HEADER_SIZE
    pending_tx: list[tuple[int, bytes]] = []
    out_pages = list(pages)

    while offset + frame_size <= len(wal_bytes):
        pgno, db_size_after_commit, salt1, salt2, _fcsum1, _fcsum2 = struct.unpack_from(
            ">IIIIII", wal_bytes, offset
        )
        if salt1 != wal_salt1 or salt2 != wal_salt2 or pgno == 0:
            break
        enc_page = wal_bytes[offset + WAL_FRAME_HEADER_SIZE : offset + frame_size]
        dec_page = _decrypt_sqlcipher4_page(enc_page, pgno, raw_key_32b, mac_key, page_size)
        pending_tx.append((pgno, dec_page))

        if db_size_after_commit > 0:
            while len(out_pages) < db_size_after_commit:
                out_pages.append(b"\x00" * page_size)
            for p_num, p_data in pending_tx:
                if 1 <= p_num <= len(out_pages):
                    out_pages[p_num - 1] = p_data
            if len(out_pages) > db_size_after_commit:
                out_pages = out_pages[:db_size_after_commit]
            pending_tx.clear()

        offset += frame_size

    return out_pages


def decrypt_sqlcipher4_db_bytes(
    encrypted_db: bytes,
    raw_key_32b: bytes,
    page_size: int = SQLCIPHER4_PAGE_SIZE,
    *,
    wal_bytes: bytes | None = None,
) -> bytes:
    """Decrypt a SQLCipher v4 encrypted database into standard readable SQLite3 bytes.

    Verifies HMAC-SHA512 on every page (`pgno` 1..N) and optionally overlays committed
    frames from a companion `.db-wal` buffer.
    """
    if len(raw_key_32b) != 32:
        raise ValueError(f"Expected 32-byte raw key, got {len(raw_key_32b)}")
    if len(encrypted_db) < page_size or len(encrypted_db) % page_size != 0:
        raise SQLCipherDecryptionError(
            f"Encrypted DB size {len(encrypted_db)} is not a positive multiple of {page_size}"
        )
    if encrypted_db[: len(SQLITE_HEADER_MAGIC)] == SQLITE_HEADER_MAGIC:
        return encrypted_db

    salt = encrypted_db[:SQLCIPHER4_SALT_SIZE]
    mac_key = derive_sqlcipher4_hmac_key(raw_key_32b, salt)

    num_pages = len(encrypted_db) // page_size
    pages: list[bytes] = []
    for idx in range(num_pages):
        pgno = idx + 1
        enc_page = encrypted_db[idx * page_size : (idx + 1) * page_size]
        pages.append(_decrypt_sqlcipher4_page(enc_page, pgno, raw_key_32b, mac_key, page_size))

    if wal_bytes:
        pages = _apply_sqlcipher4_wal(pages, wal_bytes, raw_key_32b, mac_key, page_size)

    return b"".join(pages)


def _apply_sqlcipher4_wal_stream(
    out_fh: Any,
    wal_path: Path,
    raw_key_32b: bytes,
    mac_key: bytes,
    page_size: int,
) -> None:
    """Stream committed SQLCipher 4 WAL frames directly onto `out_fh` with O(1) memory."""
    wal_size = wal_path.stat().st_size
    if wal_size < WAL_HEADER_SIZE:
        return

    frame_size = WAL_FRAME_HEADER_SIZE + page_size
    with wal_path.open("rb") as wal_fh:
        header = wal_fh.read(WAL_HEADER_SIZE)
        if len(header) < WAL_HEADER_SIZE:
            return
        magic, _fmt, wal_page_size, _ckpt, wal_salt1, wal_salt2, _csum1, _csum2 = struct.unpack_from(
            ">IIIIIIII", header, 0
        )
        if magic not in (WAL_MAGIC_LE, WAL_MAGIC_BE) or wal_page_size != page_size:
            return

        # Pass 1: header-only scan to find committed frame boundaries (zero page buffers in RAM)
        commits: dict[int, int] = {}
        frame_idx = 0
        offset = WAL_HEADER_SIZE
        while offset + frame_size <= wal_size:
            wal_fh.seek(offset)
            fhdr = wal_fh.read(WAL_FRAME_HEADER_SIZE)
            if len(fhdr) < WAL_FRAME_HEADER_SIZE:
                break
            pgno, db_size_after_commit, salt1, salt2, _fcsum1, _fcsum2 = struct.unpack_from(
                ">IIIIII", fhdr, 0
            )
            if salt1 != wal_salt1 or salt2 != wal_salt2 or pgno == 0:
                break
            if db_size_after_commit > 0:
                commits[frame_idx] = db_size_after_commit
            frame_idx += 1
            offset += frame_size

        if not commits:
            return

        last_commit_idx = max(commits)

        # Pass 2: decrypt one page at a time up to the last committed frame and seek-write
        wal_fh.seek(WAL_HEADER_SIZE)
        for idx in range(last_commit_idx + 1):
            fhdr = wal_fh.read(WAL_FRAME_HEADER_SIZE)
            enc_page = wal_fh.read(page_size)
            if len(fhdr) < WAL_FRAME_HEADER_SIZE or len(enc_page) < page_size:
                break
            pgno = struct.unpack_from(">I", fhdr, 0)[0]
            dec_page = _decrypt_sqlcipher4_page(enc_page, pgno, raw_key_32b, mac_key, page_size)
            out_fh.seek((pgno - 1) * page_size)
            out_fh.write(dec_page)
            if idx in commits:
                out_fh.truncate(commits[idx] * page_size)


def decrypt_sqlcipher4_db_file(
    db_path: Path,
    out_path: Path,
    raw_key_32b: bytes,
    *,
    page_size: int = SQLCIPHER4_PAGE_SIZE,
    wal_path: Path | None = None,
) -> None:
    """Stream-decrypt a SQLCipher 4 DB file (and optional `.db-wal`) to `out_path` with <2 MiB peak RAM."""
    if len(raw_key_32b) != 32:
        raise ValueError(f"Expected 32-byte raw key, got {len(raw_key_32b)}")

    src = Path(db_path)
    dst = Path(out_path)
    db_size = src.stat().st_size
    if db_size < page_size or db_size % page_size != 0:
        raise SQLCipherDecryptionError(
            f"Encrypted DB size {db_size} is not a positive multiple of {page_size}"
        )

    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as in_fh, dst.open("w+b") as out_fh:
        first_page = in_fh.read(page_size)
        if first_page[: len(SQLITE_HEADER_MAGIC)] == SQLITE_HEADER_MAGIC:
            out_fh.write(first_page)
            while True:
                chunk = in_fh.read(65536)
                if not chunk:
                    break
                out_fh.write(chunk)
            out_fh.flush()
            return

        salt = first_page[:SQLCIPHER4_SALT_SIZE]
        mac_key = derive_sqlcipher4_hmac_key(raw_key_32b, salt)

        out_fh.write(_decrypt_sqlcipher4_page(first_page, 1, raw_key_32b, mac_key, page_size))

        pgno = 2
        while True:
            enc_page = in_fh.read(page_size)
            if not enc_page:
                break
            out_fh.write(_decrypt_sqlcipher4_page(enc_page, pgno, raw_key_32b, mac_key, page_size))
            pgno += 1

        if wal_path is not None and Path(wal_path).exists():
            _apply_sqlcipher4_wal_stream(out_fh, Path(wal_path), raw_key_32b, mac_key, page_size)

        out_fh.flush()


@dataclass
class _CachedDBHandle:
    signature: tuple[int, int, int, int, str]
    conn: Any
    temp_path: Path | None = None
    is_native: bool = False
    is_plain: bool = False
    st_ino: int = 0
    last_used_at: float | None = None


def _is_transient_lock_error(exc: Exception) -> bool:
    """Return True if `exc` is a SQLite/SQLCipher OperationalError caused by a lock or busy DB."""
    is_op_err = isinstance(exc, sqlite3.OperationalError) or type(exc).__name__ == "OperationalError"
    if not is_op_err:
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class SQLCipherPool:
    """Read-only SQLCipher 4 / plain SQLite connection pool with LRU eviction and inode validation."""

    def __init__(
        self,
        db_storage_dir: Path,
        keys: dict[str, str] | None = None,
        *,
        prefer_native: bool = True,
        max_open_handles: int = 10,
        cache_size_kib: int = 2048,
    ) -> None:
        self.db_storage_dir = Path(db_storage_dir)
        self._keys: dict[str, str] = {}
        self._prefer_native = prefer_native
        self._max_open_handles = max(1, int(max_open_handles))
        self._cache_size_kib = max(256, int(cache_size_kib))
        self._lock = threading.RLock()
        self._cache: OrderedDict[str, _CachedDBHandle] = OrderedDict()
        self._db_list_cache: tuple[float, int, list[str]] | None = None
        self._temp_dir = Path(tempfile.mkdtemp(prefix="wxbox_sqlcipher_"))
        if keys:
            self.update_keys(keys)

    def set_storage_dir(self, db_storage_dir: Path) -> None:
        """Thread-safely switch `db_storage_dir` (e.g. on account switch) and close all open handles."""
        new_dir = Path(db_storage_dir)
        with self._lock:
            self.db_storage_dir = new_dir
            self._db_list_cache = None
            for rel in list(self._cache.keys()):
                self._close_handle(rel)

    def update_keys(self, keys: dict[str, str]) -> None:
        """Update raw hex keys `{db_rel_path: hex64}` and invalidate affected handles."""
        with self._lock:
            self._db_list_cache = None
            for k, v in keys.items():
                rel = k.replace("\\", "/")
                norm = v.strip().lower()
                if self._keys.get(rel) != norm:
                    self._keys[rel] = norm
                    self._close_handle(rel)

    def list_databases(self) -> list[str]:
        """Return sorted POSIX relative paths of all `.db` files under `db_storage_dir`."""
        with self._lock:
            storage_dir = self.db_storage_dir
            cached = self._db_list_cache
        if not storage_dir.exists():
            return []
        try:
            root_mtime = storage_dir.stat().st_mtime_ns
            for sub_name in ("message", "media"):
                sub_dir = storage_dir / sub_name
                if sub_dir.is_dir():
                    root_mtime ^= sub_dir.stat().st_mtime_ns
        except OSError:
            root_mtime = 0
        now = time.monotonic()
        if cached is not None and cached[1] == root_mtime and (now - cached[0]) < 1.0:
            return list(cached[2])
        result: list[str] = []
        for path in sorted(storage_dir.rglob("*.db")):
            if path.is_file():
                result.append(path.relative_to(storage_dir).as_posix())
        with self._lock:
            if self.db_storage_dir == storage_dir:
                self._db_list_cache = (now, root_mtime, result)
        return list(result)

    def query(
        self,
        db_rel_path: str,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]:
        """Execute a read-only SQL query and return rows as dictionaries."""
        rel = db_rel_path.replace("\\", "/")
        with self._lock:
            conn = self._get_connection(rel)
            cur = conn.execute(sql, params)
            try:
                cols = [desc[0] for desc in (cur.description or ())]
                rows = cur.fetchall()
                return [dict(zip(cols, row, strict=False)) for row in rows]
            finally:
                cur.close()

    def shrink_memory(self, *, idle_close_sec: float | None = None) -> int:
        """Close idle DB handles older than `idle_close_sec` and run `PRAGMA shrink_memory` on remaining ones."""
        now = time.monotonic()
        closed = 0
        with self._lock:
            if idle_close_sec is not None and idle_close_sec >= 0.0:
                stale = [
                    rel
                    for rel, handle in list(self._cache.items())
                    if handle.last_used_at is not None and (now - handle.last_used_at) >= idle_close_sec
                ]
                for rel in stale:
                    self._close_handle(rel)
                    closed += 1
            for handle in self._cache.values():
                try:
                    handle.conn.execute("PRAGMA shrink_memory")
                except Exception:
                    pass
        return closed

    def close(self) -> None:
        """Close all open SQLite handles and delete temporary decrypted snapshots."""
        with self._lock:
            for rel in list(self._cache.keys()):
                self._close_handle(rel)
            try:
                for leftover in self._temp_dir.iterdir():
                    leftover.unlink(missing_ok=True)
                self._temp_dir.rmdir()
            except OSError:
                pass

    def _close_handle(self, rel: str) -> None:
        handle = self._cache.pop(rel, None)
        if handle is None:
            return
        self._dispose_handle(handle)

    @staticmethod
    def _dispose_handle(handle: _CachedDBHandle) -> None:
        try:
            handle.conn.close()
        except Exception:
            pass
        if handle.temp_path is not None:
            try:
                handle.temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _put_cache(self, rel: str, handle: _CachedDBHandle) -> None:
        old = self._cache.pop(rel, None)
        if old is not None:
            self._dispose_handle(old)
        if handle.last_used_at is None:
            handle.last_used_at = time.monotonic()
        self._cache[rel] = handle
        while len(self._cache) > self._max_open_handles:
            _, evicted = self._cache.popitem(last=False)
            self._dispose_handle(evicted)

    def _stat_signature(
        self,
        db_path: Path,
        key_hex: str,
        *,
        db_stat: os.stat_result | None = None,
    ) -> tuple[int, int, int, int, str]:
        st = db_stat if db_stat is not None else db_path.stat()
        wal_path = Path(f"{db_path}-wal")
        try:
            wst = wal_path.stat()
            return (st.st_mtime_ns, st.st_size, wst.st_mtime_ns, wst.st_size, key_hex)
        except OSError:
            return (st.st_mtime_ns, st.st_size, 0, 0, key_hex)

    def _get_connection(self, rel: str) -> Any:
        db_path = self.db_storage_dir / rel
        registered_key = self._keys.get(rel, "")

        # Fast-path for live cached native SQLCipher or plain SQLite handles:
        # at most one `db_path.stat()` checking inode hasn't rotated and file is non-empty,
        # without re-opening the file to read the 16-byte header on every query.
        cached = self._cache.get(rel)
        if cached is not None:
            if cached.is_native and cached.signature[4] == registered_key:
                try:
                    st = db_path.stat()
                except FileNotFoundError:
                    self._close_handle(rel)
                    raise FileNotFoundError(f"Database not found: {db_path}") from None
                if st.st_ino == cached.st_ino and st.st_size > 0:
                    cached.last_used_at = time.monotonic()
                    self._cache.move_to_end(rel)
                    return cached.conn
                self._close_handle(rel)
            elif cached.is_plain and not registered_key:
                try:
                    st = db_path.stat()
                except FileNotFoundError:
                    self._close_handle(rel)
                    raise FileNotFoundError(f"Database not found: {db_path}") from None
                if st.st_ino == cached.st_ino and st.st_size > 0:
                    cached.last_used_at = time.monotonic()
                    self._cache.move_to_end(rel)
                    return cached.conn
                self._close_handle(rel)
            else:
                try:
                    st = db_path.stat()
                except FileNotFoundError:
                    self._close_handle(rel)
                    raise FileNotFoundError(f"Database not found: {db_path}") from None
                sig = self._stat_signature(db_path, registered_key, db_stat=st)
                if cached.signature == sig and st.st_ino == cached.st_ino and st.st_size > 0:
                    cached.last_used_at = time.monotonic()
                    self._cache.move_to_end(rel)
                    return cached.conn
                self._close_handle(rel)

        try:
            st = db_path.stat()
        except FileNotFoundError:
            raise FileNotFoundError(f"Database not found: {db_path}") from None

        with db_path.open("rb") as fh:
            header = fh.read(len(SQLITE_HEADER_MAGIC))

        is_plain = header == SQLITE_HEADER_MAGIC
        key_hex = "" if is_plain else registered_key
        sig = self._stat_signature(db_path, key_hex, db_stat=st)

        if is_plain:
            uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
            conn.execute(f"PRAGMA cache_size = -{self._cache_size_kib}")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA query_only = ON")
            self._put_cache(
                rel,
                _CachedDBHandle(
                    signature=sig,
                    conn=conn,
                    is_plain=True,
                    st_ino=st.st_ino,
                ),
            )
            return conn

        if not key_hex:
            raise KeyError(f"No SQLCipher key registered for encrypted database '{rel}'")

        raw_key = bytes.fromhex(key_hex)

        # Prefer native sqlcipher3 if available (Linux container with sqlcipher3 installed)
        if self._prefer_native and sqlcipher3 is not None:
            retry_delays = (0.03, 0.06, 0.12)
            for attempt in range(len(retry_delays) + 1):
                try:
                    conn = self._open_native_sqlcipher(db_path, key_hex)
                    if self._cache_size_kib != 2048:
                        conn.execute(f"PRAGMA cache_size = -{self._cache_size_kib}")
                    self._put_cache(
                        rel,
                        _CachedDBHandle(
                            signature=sig,
                            conn=conn,
                            is_native=True,
                            st_ino=st.st_ino,
                        ),
                    )
                    return conn
                except Exception as exc:
                    if _is_transient_lock_error(exc):
                        if attempt < len(retry_delays):
                            time.sleep(retry_delays[attempt])
                            continue
                        raise
                    logger.debug(
                        "Native sqlcipher3 open failed for %s (%s); falling back to Python",
                        rel,
                        exc,
                    )
                    break

        # Streaming pure-Python SQLCipher 4 decryption with WAL overlay (<2 MiB peak RAM)
        wal_path = Path(f"{db_path}-wal")
        safe_name = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:16] + ".sqlite"
        tmp_path = self._temp_dir / safe_name
        decrypt_sqlcipher4_db_file(
            db_path,
            tmp_path,
            raw_key,
            wal_path=wal_path if wal_path.exists() else None,
        )
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)

        uri = f"file:{tmp_path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
        conn.execute(f"PRAGMA cache_size = -{self._cache_size_kib}")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA query_only = ON")
        self._put_cache(
            rel,
            _CachedDBHandle(
                signature=sig,
                conn=conn,
                temp_path=tmp_path,
                st_ino=st.st_ino,
            ),
        )
        return conn

    @staticmethod
    def _open_native_sqlcipher(db_path: Path, key_hex: str) -> Any:
        with db_path.open("rb") as fh:
            salt_hex = fh.read(SQLCIPHER4_SALT_SIZE).hex()

        def _configure(conn: Any) -> Any:
            conn.execute(f"PRAGMA key = \"x'{key_hex}{salt_hex}'\"")
            conn.execute("PRAGMA cipher_page_size = 4096")
            conn.execute("PRAGMA kdf_iter = 256000")
            conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512")
            conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512")
            conn.execute("PRAGMA cache_size = -2048")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA busy_timeout = 3000")
            conn.execute("PRAGMA query_only = ON")
            cur = conn.execute("SELECT count(*) FROM sqlite_master")
            try:
                cur.fetchone()
            finally:
                cur.close()
            return conn

        uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
        try:
            conn = sqlcipher3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
            try:
                return _configure(conn)
            except Exception:
                conn.close()
                raise
        except Exception as first_exc:
            if _is_transient_lock_error(first_exc):
                raise
            # Fallback when WAL DB lacks -shm for mode=ro URI; still enforce query_only=ON
            conn = sqlcipher3.connect(str(db_path), check_same_thread=False, isolation_level=None)
            try:
                return _configure(conn)
            except Exception:
                conn.close()
                raise
