"""Behavior-driven regression tests for `wechat_box` Phases 1-3 optimizations & refactoring.

Covers:
1. SQLCipherPool: LRU handle eviction, 16 MiB cache_size / MEMORY temp_store pragmas, autocommit
   mode, native handle fast-path & inode rotation, transient lock retry without `/tmp` fallback,
   and thread-safe `set_storage_dir()`.
2. KeyExtractor: Cold-DB backoff preventing repeated `/proc/<pid>/mem` scans until file mtime/WAL
   or PID changes.
3. `.dat` V4 O(1)-RAM seekable streaming parity against `decrypt_dat_bytes` across arbitrary byte
   ranges (AES-128-ECB head + raw middle + XOR tail) without full-file reads.
4. Block-packed `Isaac64.keystream()` exact vector & misaligned-size parity + `SnsManager` 512 MiB /
   512-item defaults, disk cache rehydration, 24h orphan upload sweep, and streaming CDN decrypt.
5. DBWatcher & modular `wechat_box.watcher`: dirty-WAL skipping, lightweight tail-mutation probe,
   O(1) batched `events` pruning + `media_index`/`friend_requests` bounds, `MediaFileLocator`
   incremental indexing, index-friendly `svr_id` & bounded viewport queries, and account-switch reset.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import struct
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import wechat_box.sqlcipher_pool as pool_mod
from wechat_box.dat_decrypt import (
    DEFAULT_V4_V1_AES_KEY,
    V4_MAGIC_V1,
    V4_MAGIC_V2,
    decrypt_dat_bytes,
    stream_decrypted_dat,
)
from wechat_box.db_watcher import DBWatcher
from wechat_box.key_extractor import (
    SQLCIPHER4_HMAC_SIZE,
    SQLCIPHER4_IV_SIZE,
    SQLCIPHER4_PAGE_SIZE,
    SQLCIPHER4_SALT_SIZE,
    KeyExtractor,
    derive_sqlcipher4_hmac_key,
)
from wechat_box.parser import parse_wcdb_message
from wechat_box.sns import (
    _SNS_MEDIA_DISK_CACHE_MAX_BYTES,
    _SNS_MEDIA_DISK_CACHE_MAX_ITEMS,
    Isaac64,
    SnsManager,
    isaac64_self_test,
    xor_keystream,
)
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.watcher import EventStore, MediaFileLocator


def _make_plain_db(path: Path, value: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE kv (v INTEGER)")
    conn.execute("INSERT INTO kv VALUES (?)", (value,))
    conn.commit()
    conn.close()


def _make_v4_dat(
    plain: bytes,
    *,
    magic: bytes,
    aes_size: int,
    xor_size: int,
    aes_key: bytes,
    xor_key: int,
    explicit_full_pkcs7_block: bool = False,
) -> bytes:
    head = plain[:aes_size]
    middle = plain[aes_size : len(plain) - xor_size if xor_size > 0 else len(plain)]
    tail = plain[len(plain) - xor_size :] if xor_size > 0 else b""

    aes_ct = b""
    if aes_size > 0:
        cipher = Cipher(algorithms.AES(aes_key), modes.ECB())
        enc = cipher.encryptor()
        rem = aes_size % 16
        if rem != 0:
            pad_len = 16 - rem
            padded = head + bytes([pad_len] * pad_len)
        elif explicit_full_pkcs7_block:
            padded = head + (b"\x10" * 16)
        else:
            padded = head
        aes_ct = enc.update(padded) + enc.finalize()

    tail_ct = bytes(b ^ (xor_key & 0xFF) for b in tail) if tail else b""
    header = magic + struct.pack("<II", aes_size, xor_size) + b"\x00"
    return header + aes_ct + middle + tail_ct


def _make_fake_encrypted_page1(raw_key: bytes, salt: bytes) -> bytes:
    """Build a valid SQLCipher 4 Page 1 with authentic HMAC-SHA512 so KeyExtractor accepts it."""
    body = b"\x11" * (SQLCIPHER4_PAGE_SIZE - SQLCIPHER4_SALT_SIZE - SQLCIPHER4_IV_SIZE - SQLCIPHER4_HMAC_SIZE)
    iv = b"\x22" * SQLCIPHER4_IV_SIZE
    mac_key = derive_sqlcipher4_hmac_key(raw_key, salt)
    import hmac

    mac = hmac.new(mac_key, body + iv + struct.pack("<I", 1), hashlib.sha512).digest()
    return salt + body + iv + mac


# ---------------------------------------------------------------------------
# 1. SQLCipherPool: LRU eviction, pragmas, autocommit, inode rotation, locks
# ---------------------------------------------------------------------------


def test_sqlcipher_pool_lru_eviction_pragmas_and_autocommit(tmp_path: Path) -> None:
    db_dir = tmp_path / "db_storage"
    for i in range(5):
        _make_plain_db(db_dir / f"db_{i}.db", i * 10)

    pool = SQLCipherPool(db_dir, max_open_handles=3)
    try:
        # Open db_0, db_1, db_2
        for i in range(3):
            assert pool.query(f"db_{i}.db", "SELECT v FROM kv") == [{"v": i * 10}]
        assert list(pool._cache.keys()) == ["db_0.db", "db_1.db", "db_2.db"]

        # Verify autocommit mode + 16 MiB cache_size + MEMORY temp_store
        h0 = pool._cache["db_0.db"]
        assert h0.conn.isolation_level is None
        cache_size = h0.conn.execute("PRAGMA cache_size").fetchone()[0]
        temp_store = h0.conn.execute("PRAGMA temp_store").fetchone()[0]
        assert cache_size == -16384
        assert temp_store == 2  # MEMORY

        # Touch db_0 to promote it in LRU -> db_1 becomes least-recently-used
        assert pool.query("db_0.db", "SELECT v FROM kv") == [{"v": 0}]
        h1_conn = pool._cache["db_1.db"].conn

        # Opening db_3 must evict & close db_1
        assert pool.query("db_3.db", "SELECT v FROM kv") == [{"v": 30}]
        assert len(pool._cache) == 3
        assert "db_1.db" not in pool._cache
        assert list(pool._cache.keys()) == ["db_2.db", "db_0.db", "db_3.db"]
        with pytest.raises(sqlite3.ProgrammingError):
            h1_conn.execute("SELECT 1")
    finally:
        pool.close()


def test_sqlcipher_pool_inode_rotation_and_set_storage_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dir_a = tmp_path / "acct_a" / "db_storage"
    dir_b = tmp_path / "acct_b" / "db_storage"
    db_a = dir_a / "contact.db"
    db_b = dir_b / "contact.db"
    _make_plain_db(db_a, 111)
    _make_plain_db(db_b, 222)

    pool = SQLCipherPool(dir_a)
    try:
        assert pool.query("contact.db", "SELECT v FROM kv") == [{"v": 111}]
        old_conn = pool._cache["contact.db"].conn

        # Simulate inode rotation (file replaced by WeChat)
        pool._cache["contact.db"].st_ino = -999999
        assert pool.query("contact.db", "SELECT v FROM kv") == [{"v": 111}]
        new_conn = pool._cache["contact.db"].conn
        assert new_conn is not old_conn
        with pytest.raises(sqlite3.ProgrammingError):
            old_conn.execute("SELECT 1")

        # Switch storage directory atomically: closes all old handles and queries new account
        pool.set_storage_dir(dir_b)
        assert len(pool._cache) == 0
        with pytest.raises(sqlite3.ProgrammingError):
            new_conn.execute("SELECT 1")
        assert pool.query("contact.db", "SELECT v FROM kv") == [{"v": 222}]
    finally:
        pool.close()


def test_sqlcipher_pool_native_fast_path_and_transient_lock_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_dir = tmp_path / "db_storage"
    db_dir.mkdir(parents=True)
    enc_db = db_dir / "message_0.db"
    raw_key = bytes.fromhex("ab" * 32)
    salt = bytes.fromhex("cd" * 16)
    enc_db.write_bytes(_make_fake_encrypted_page1(raw_key, salt))

    # Build a fake native sqlcipher3 connection backed by an in-memory SQLite DB
    mem_conns: list[sqlite3.Connection] = []
    open_attempts = 0
    fail_times = 2

    class _FakeNativeMod:
        @staticmethod
        def connect(*_args: Any, **_kwargs: Any) -> sqlite3.Connection:
            raise AssertionError("connect shouldn't be invoked directly when _open_native_sqlcipher is mocked")

    def _fake_open_native(db_path: Path, key_hex: str) -> sqlite3.Connection:
        nonlocal open_attempts
        open_attempts += 1
        if open_attempts <= fail_times:
            raise sqlite3.OperationalError("database is locked")
        c = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        c.execute("CREATE TABLE t (x INTEGER)")
        c.execute("INSERT INTO t VALUES (42)")
        mem_conns.append(c)
        return c

    fallback_called = False

    def _forbid_python_fallback(*_args: Any, **_kwargs: Any) -> None:
        nonlocal fallback_called
        fallback_called = True
        raise AssertionError("Must NOT fall back to pure-Python /tmp decryption on transient lock!")

    monkeypatch.setattr(pool_mod, "sqlcipher3", _FakeNativeMod)
    monkeypatch.setattr(SQLCipherPool, "_open_native_sqlcipher", staticmethod(_fake_open_native))
    monkeypatch.setattr(pool_mod, "decrypt_sqlcipher4_db_file", _forbid_python_fallback)
    monkeypatch.setattr(pool_mod.time, "sleep", lambda _s: None)

    pool = SQLCipherPool(db_dir, keys={"message_0.db": raw_key.hex()}, prefer_native=True)
    try:
        # 1. Transient lock retries succeed without falling back to pure-Python decryption
        assert pool.query("message_0.db", "SELECT x FROM t") == [{"x": 42}]
        assert open_attempts == 3
        assert fallback_called is False
        assert pool._cache["message_0.db"].is_native is True

        # 2. Fast-path: subsequent queries MUST NOT re-open the `.db` file to read the 16-byte header
        orig_open = Path.open
        header_reads = 0

        def _counting_open(self: Path, *args: Any, **kwargs: Any):
            nonlocal header_reads
            if self == enc_db:
                header_reads += 1
            return orig_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", _counting_open)
        for _ in range(5):
            assert pool.query("message_0.db", "SELECT x FROM t") == [{"x": 42}]
        assert header_reads == 0
        assert open_attempts == 3

        # 3. Persistent busy/locked error re-raises OperationalError instead of /tmp decryption
        pool._close_handle("message_0.db")
        open_attempts = 0
        fail_times = 10
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            pool.query("message_0.db", "SELECT x FROM t")
        assert fallback_called is False
    finally:
        pool.close()


# ---------------------------------------------------------------------------
# 2. KeyExtractor Cold-DB Backoff
# ---------------------------------------------------------------------------


def test_key_extractor_cold_db_backoff_and_mtime_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_dir = tmp_path / "db_storage"
    db_dir.mkdir(parents=True)
    cold_db = db_dir / "cold_archive.db"
    raw_key = bytes.fromhex("12" * 32)
    salt = bytes.fromhex("34" * 16)
    cold_db.write_bytes(_make_fake_encrypted_page1(raw_key, salt))
    keys_cache = tmp_path / "db_keys.json"

    scan_calls = 0

    def _fake_scan(self: KeyExtractor, pid: int, targets: list[Any], found: dict[str, bytes]) -> None:
        nonlocal scan_calls
        scan_calls += 1

    monkeypatch.setattr(KeyExtractor, "_scan_proc_memory", _fake_scan)

    # First attempt scans memory once and puts cold_archive.db into backoff
    ext1 = KeyExtractor(db_dir, keys_cache, cold_db_base_backoff_s=60.0)
    ext1.clear_cold_db_backoff()
    assert ext1.extract_for_pid(5001) == {}
    assert scan_calls == 1

    # Second attempt (even via a fresh KeyExtractor instance!) skips memory scan while file untouched
    ext2 = KeyExtractor(db_dir, keys_cache, cold_db_base_backoff_s=60.0)
    assert ext2.extract_for_pid(5001) == {}
    assert scan_calls == 1

    # Touching companion `.db-wal` invalidates backoff and triggers a scan
    wal_path = db_dir / "cold_archive.db-wal"
    wal_path.write_bytes(b"\x00" * 32)
    assert ext2.extract_for_pid(5001) == {}
    assert scan_calls == 2

    # Unchanged again -> skipped
    assert ext2.extract_for_pid(5001) == {}
    assert scan_calls == 2

    # PID change invalidates backoff immediately
    assert ext2.extract_for_pid(5002) == {}
    assert scan_calls == 3


# ---------------------------------------------------------------------------
# 3. O(1)-RAM V4 `.dat` Seekable Streaming Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("magic", "aes_key", "aes_size", "xor_size", "full_pkcs7", "explicit_xor"),
    [
        (V4_MAGIC_V1, DEFAULT_V4_V1_AES_KEY, 1024, 64, False, None),
        (V4_MAGIC_V1, DEFAULT_V4_V1_AES_KEY, 1024, 64, True, None),
        (V4_MAGIC_V2, b"0123456789abcdef", 103, 97, False, 0x5A),
        (V4_MAGIC_V2, b"fedcba9876543210", 16, 0, False, None),
        (V4_MAGIC_V1, DEFAULT_V4_V1_AES_KEY, 0, 50, False, 0xA5),
    ],
)
def test_v4_dat_seekable_streaming_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    magic: bytes,
    aes_key: bytes,
    aes_size: int,
    xor_size: int,
    full_pkcs7: bool,
    explicit_xor: int | None,
) -> None:
    # Build a synthetic JPEG payload with valid header and EOI trailer
    plain = b"\xff\xd8\xff\xe0" + bytes((i * 37 + 13) & 0xFF for i in range(4090)) + b"\xff\xd9"
    xor_key = explicit_xor if explicit_xor is not None else 0x3C
    dat_bytes = _make_v4_dat(
        plain,
        magic=magic,
        aes_size=aes_size,
        xor_size=xor_size,
        aes_key=aes_key,
        xor_key=xor_key,
        explicit_full_pkcs7_block=full_pkcs7,
    )
    dat_path = tmp_path / "sample.dat"
    dat_path.write_bytes(dat_bytes)

    expected_plain, expected_mime = decrypt_dat_bytes(
        dat_bytes,
        xor_key=explicit_xor,
        aes_key=aes_key if magic == V4_MAGIC_V2 else None,
    )
    assert expected_plain == plain
    assert expected_mime == "image/jpeg"

    # Forbid calling full-file `read_bytes()` during streaming
    def _forbid_read_bytes(self: Path) -> bytes:
        raise AssertionError("stream_decrypted_dat must not call Path.read_bytes()")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)

    total = len(plain)
    test_ranges: list[tuple[int, int | None]] = [
        (0, None),
        (0, 0),
        (0, 15),
        (7, 23),
        (max(0, aes_size - 5), min(total - 1, aes_size + 25)),
        (max(0, total - xor_size - 17), min(total - 1, total - max(1, xor_size // 2))),
        (total - 1, total - 1),
        (13, total - 19),
    ]
    for start, end in test_ranges:
        it, reported_size, mime = stream_decrypted_dat(
            dat_path,
            start=start,
            end=end,
            xor_key=explicit_xor,
            aes_key=aes_key if magic == V4_MAGIC_V2 else None,
            chunk_size=37,
        )
        assert reported_size == total
        assert mime == expected_mime
        actual_end = total - 1 if end is None else end
        got = b"".join(it)
        assert got == plain[start : actual_end + 1]


# ---------------------------------------------------------------------------
# 4. Block-Packed Isaac64 Parity & Streaming SnsManager Cache
# ---------------------------------------------------------------------------


def test_isaac64_block_packed_parity_and_chunked_xor() -> None:
    assert isaac64_self_test() is True

    for seed in (0, 1, 9876543210987654321, (1 << 64) - 1):
        for pre_consume in (0, 3, 255, 256):
            for size in (0, 1, 7, 8, 9, 15, 16, 2040, 2047, 2048, 2049, 4100):
                fast = Isaac64(seed)
                ref = Isaac64(seed)
                for _ in range(pre_consume):
                    assert fast.next_u64() == ref.next_u64()
                got = fast.keystream(size)
                n_words = (size + 7) // 8
                expected = struct.pack(f">{n_words}Q", *(ref.next_u64() for _ in range(n_words)))[:size]
                assert got == expected
                # Verify subsequent generator state stays aligned
                assert fast.next_u64() == ref.next_u64()

    # Chunked XOR (> 64 KiB) matches byte-wise XOR and preserves tail
    payload = bytes((i * 19) & 0xFF for i in range(180_000))
    ks = Isaac64(42).keystream(131072)
    xored = xor_keystream(payload, ks)
    assert len(xored) == len(payload)
    assert xored[131072:] == payload[131072:]
    assert xor_keystream(xored, ks) == payload


async def test_sns_cache_defaults_rehydration_orphan_sweep_and_streaming_decrypt(tmp_path: Path) -> None:
    assert _SNS_MEDIA_DISK_CACHE_MAX_ITEMS == 512
    assert _SNS_MEDIA_DISK_CACHE_MAX_BYTES == 512 * 1024 * 1024

    db_dir = tmp_path / "db_storage"
    db_dir.mkdir(parents=True)
    pool = SQLCipherPool(db_dir)
    staging = tmp_path / "sns_staging"
    cache_dir = staging / "media_cache"
    uploads_dir = staging / "uploads"
    cache_dir.mkdir(parents=True)
    uploads_dir.mkdir(parents=True)

    # Pre-populate disk cache with 2 valid files (older & newer) + 1 stale .tmp file
    older = cache_dir / "old_key.jpg"
    newer = cache_dir / "new_key.png"
    stale_tmp = cache_dir / ".stale.1234.tmp"
    older.write_bytes(b"\xff\xd8\xff\xe0" + b"a" * 32)
    newer.write_bytes(b"\x89PNG\r\n\x1a\n" + b"b" * 32)
    stale_tmp.write_bytes(b"partial")
    os.utime(older, (time.time() - 3600, time.time() - 3600))
    os.utime(newer, (time.time() - 10, time.time() - 10))

    # Pre-populate uploads_dir with 1 old (>24h) orphan and 1 fresh upload
    old_orphan = uploads_dir / "mup_old_orphan"
    old_orphan.mkdir()
    (old_orphan / "a.jpg").write_bytes(b"old")
    old_ts = time.time() - (25 * 3600)
    os.utime(old_orphan, (old_ts, old_ts))

    fresh_dir = uploads_dir / "mup_fresh"
    fresh_dir.mkdir()
    (fresh_dir / "b.jpg").write_bytes(b"fresh")

    # Mock CDN server delivering ISAAC-64 encrypted JPEG (with 24B WeChat trailer) & >128KiB video
    key = 7777777777777777
    plain_jpeg = b"\xff\xd8\xff\xe0" + (b"\x44" * 512) + b"\xff\xd9"
    trailer = b"\x75\xf0\xd3\x3c\x00\x00\x00\x00" + hashlib.md5(plain_jpeg).digest()
    enc_jpeg = xor_keystream(plain_jpeg + trailer, Isaac64(key).keystream(len(plain_jpeg) + len(trailer)))

    plain_mp4 = b"\x00\x00\x00\x18ftypmp42" + bytes((i * 7) & 0xFF for i in range(150_000))
    enc_mp4 = xor_keystream(plain_mp4, Isaac64(key).keystream(131072))

    def _handler(request: httpx.Request) -> httpx.Response:
        if "img" in str(request.url):
            return httpx.Response(200, content=enc_jpeg, headers={"x-enc": "1"})
        return httpx.Response(200, content=enc_mp4, headers={"x-enc": "1"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    sns = SnsManager(
        pool,
        staging_dir=staging,
        http_client=client,
        allow_test_hosts=True,
    )
    try:
        # Rehydrated in mtime order (older first, newer second); stale .tmp removed
        assert list(sns._media_index.keys()) == ["old_key", "new_key"]
        assert not stale_tmp.exists()
        # Orphan upload (>24h) swept; fresh upload preserved
        assert not old_orphan.exists()
        assert fresh_dir.exists()

        # Stream-download + off-thread ISAAC-64 decrypt JPEG & MP4
        img_path, img_mime = await sns.resolve_cdn_media_file(
            cache_id="m1:0",
            raw_url="http://127.0.0.1/img/0",
            key=str(key),
            is_video=False,
            encrypted_hint=True,
        )
        assert img_mime == "image/jpeg"
        assert img_path.read_bytes() == plain_jpeg

        vid_path, vid_mime = await sns.resolve_cdn_media_file(
            cache_id="m2:0",
            raw_url="http://127.0.0.1/vid.mp4",
            key=str(key),
            is_video=True,
            encrypted_hint=True,
        )
        assert vid_mime == "video/mp4"
        assert vid_path.read_bytes() == plain_mp4
        # No leftover .tmp files in cache_dir
        assert not [p for p in cache_dir.iterdir() if p.name.endswith(".tmp")]
    finally:
        await sns.close()
        await client.aclose()
        pool.close()


# ---------------------------------------------------------------------------
# 5. DBWatcher: Dirty-WAL Skipping, Lightweight Tail Mutation, MediaFileLocator,
#    O(1) EventStore Maintenance, Index-Friendly svr_id & Account Switch Reset
# ---------------------------------------------------------------------------


def _setup_multi_shard_dbs(tmp_path: Path) -> tuple[Path, Path, Path, Path, str]:
    acct_dir = tmp_path / "wxid_me_1234"
    db_dir = acct_dir / "db_storage"
    media_root = acct_dir / "msg"
    db_dir.mkdir(parents=True)
    media_root.mkdir(parents=True)

    # contact.db
    cdb = db_dir / "contact" / "contact.db"
    cdb.parent.mkdir(parents=True)
    c = sqlite3.connect(str(cdb))
    c.execute("CREATE TABLE contact (username TEXT, alias TEXT, nick_name TEXT, remark TEXT, type INTEGER)")
    c.execute("INSERT INTO contact VALUES ('wxid_alice', 'alice_a', 'Alice', 'AliceR', 0)")
    c.execute("INSERT INTO contact VALUES ('wxid_bob', 'bob_a', 'Bob', '', 0)")
    c.commit()
    c.close()

    # message_0.db (alice) & message_1.db (bob)
    t_alice = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"
    t_bob = f"Msg_{hashlib.md5(b'wxid_bob').hexdigest()}"
    m0 = db_dir / "message" / "message_0.db"
    m1 = db_dir / "message" / "message_1.db"
    m0.parent.mkdir(parents=True)
    for mpath, uname, tname in ((m0, "wxid_alice", t_alice), (m1, "wxid_bob", t_bob)):
        mc = sqlite3.connect(str(mpath))
        mc.execute("PRAGMA journal_mode = WAL")
        mc.execute("CREATE TABLE Name2Id (user_name TEXT)")
        mc.execute("INSERT INTO Name2Id VALUES (?)", (uname,))
        mc.execute(
            f'CREATE TABLE "{tname}" ('
            "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
            "create_time INTEGER, is_sender INTEGER, message_content BLOB, packed_info_data BLOB)"
        )
        mc.execute(
            f'INSERT INTO "{tname}" VALUES (1, 1001, 1, 1700000001, 0, ?, NULL)',
            ("hello baseline",),
        )
        mc.commit()
        mc.close()

    return db_dir, media_root, m0, m1, t_alice


async def test_db_watcher_dirty_wal_skipping_and_lightweight_tail_mutation(tmp_path: Path) -> None:
    db_dir, media_root, m0, _m1, t_alice = _setup_multi_shard_dbs(tmp_path)
    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        media_wait_timeout=0.0,
        start_from_high_watermark=True,
        self_wxid="wxid_me",
    )

    recorded_queries: list[tuple[str, str]] = []
    orig_query = pool.query

    def _spy_query(db_rel_path: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        recorded_queries.append((db_rel_path.replace("\\", "/"), sql))
        return orig_query(db_rel_path, sql, params)

    pool.query = _spy_query  # type: ignore[method-assign]
    try:
        # 1. Bootstrap poll
        assert await watcher.poll_once() == 0

        # 2. Clean poll with no file changes -> ZERO queries against any message/contact DB!
        recorded_queries.clear()
        assert await watcher.poll_once() == 0
        assert recorded_queries == []

        # 3. Insert a 49/74 `file_pending` row into message_0.db ONLY (message_1.db stays clean)
        pending_xml = "<msg><appmsg><title>report.pdf</title><type>74</type></appmsg></msg>"
        c = sqlite3.connect(str(m0))
        c.execute(
            f'INSERT INTO "{t_alice}" VALUES (2, 1002, 49, 1700000002, 0, ?, NULL)',
            (pending_xml,),
        )
        c.commit()
        c.close()

        recorded_queries.clear()
        assert await watcher.poll_once() == 0
        queried_dbs = {db for db, _ in recorded_queries}
        assert "message/message_0.db" in queried_dbs
        assert "message/message_1.db" not in queried_dbs

        # 4. Dirty message_0.db with a plain text insert: tail-mutation check MUST use lightweight
        #    `SELECT local_id, "local_type" ...` and MUST NOT run `SELECT * ... WHERE local_id <= ?`
        c = sqlite3.connect(str(m0))
        c.execute(
            f'INSERT INTO "{t_alice}" VALUES (3, 1003, 1, 1700000003, 0, ?, NULL)',
            ("ping",),
        )
        c.commit()
        c.close()

        recorded_queries.clear()
        assert await watcher.poll_once() == 1
        assert not any("SELECT *" in sql and "local_id <=" in sql for _, sql in recorded_queries)
        assert any('SELECT local_id, "local_type"' in sql for _, sql in recorded_queries)

        # 5. Mutate row 2 in-place from 49/74 -> 49/6 (completed file)
        done_xml = (
            "<msg><appmsg><title>report.pdf</title><type>6</type>"
            "<appattach><totallen>1234</totallen><fileext>pdf</fileext></appattach></appmsg></msg>"
        )
        c = sqlite3.connect(str(m0))
        c.execute(f'UPDATE "{t_alice}" SET message_content = ? WHERE local_id = 2', (done_xml,))
        c.commit()
        c.close()
        # Bump mtime explicitly to guarantee distinct stat signature on coarse-clock FS
        st = m0.stat()
        os.utime(m0, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        assert await watcher.poll_once() == 1
        evs = watcher.get_events_after(0, limit=50)
        file_evs = [e for e in evs if e["data"].get("msg_type") == "file"]
        assert len(file_evs) == 1
        assert file_evs[0]["data"]["local_id"] == 2
        assert file_evs[0]["data"]["media"]["filename"] == "report.pdf"
    finally:
        await watcher.stop()
        pool.close()


def test_event_store_o1_pruning_maintenance_and_md5_index(tmp_path: Path) -> None:
    store = EventStore(
        tmp_path / "events.db",
        max_events=100,
        max_media_index=120,
        max_friend_requests=110,
    )
    try:
        # Emit 150 events (O(1) batched pruning; get_events_after respects max_events=100)
        for i in range(150):
            store.insert_event("test.ev", {"seq": i})
        visible = store.get_events_after(0, limit=500)
        assert len(visible) == 100
        assert visible[0]["data"]["seq"] == 50
        assert visible[-1]["data"]["seq"] == 149

        # Populate media_index and friend_requests beyond bounds
        for i in range(150):
            md5 = f"{i:032x}"
            store.record_media_index(
                {
                    "msg_uid": f"wxid_a:{i}",
                    "thread_id": "wxid_a",
                    "local_id": i,
                    "msg_type": "image",
                    "media": {"md5": md5, "filename": f"{i}.jpg", "mime": "image/jpeg"},
                },
                tmp_path / f"{i}.jpg",
                None,
                is_dat=0,
            )
            store.record_friend_request(
                {
                    "request_id": f"fr_{i}",
                    "dedup_key": f"dk_{i}",
                    "wxid": f"wxid_{i}",
                    "create_time": 1700000000 + i,
                }
            )

        # Indexed MD5 lookup works directly
        hits = store.lookup_media_by_md5(f"{149:032x}")
        assert len(hits) == 1
        assert hits[0][0] == str(tmp_path / "149.jpg")

        # Maintenance bounds media_index (120) and friend_requests (110) + passive WAL checkpoint
        assert store.run_maintenance(force=True) is True
        media_cnt = store.conn.execute("SELECT COUNT(*) FROM media_index").fetchone()[0]
        fr_cnt = store.conn.execute("SELECT COUNT(*) FROM friend_requests").fetchone()[0]
        ev_cnt = store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        assert media_cnt == 120
        assert fr_cnt == 110
        assert ev_cnt == 100
    finally:
        store.close()


def test_media_file_locator_avoids_repeated_full_scans(tmp_path: Path) -> None:
    media_root = tmp_path / "msg"
    sub_a = media_root / "2026-10"
    sub_b = media_root / "2026-11"
    sub_c = media_root / "2026-12"
    for d in (sub_a, sub_b, sub_c):
        d.mkdir(parents=True)
    for i in range(20):
        (sub_a / f"{i:032x}.jpg").write_bytes(b"\xff\xd8\xff\xe0jpg")
        (sub_b / f"{100 + i:032x}_t.jpg").write_bytes(b"\xff\xd8\xff\xe0thb")

    target_md5 = f"{7:032x}"
    locator = MediaFileLocator()

    # Initial lookup indexes the 4 directories once
    full_p, thumb_p = locator.locate([media_root], [target_md5])
    assert full_p == sub_a / f"{target_md5}.jpg"
    assert thumb_p is None
    scans_after_init = locator.scan_count
    assert scans_after_init >= 4

    # Repeated hits on existing full+thumb pairs trigger ZERO additional scandir calls!
    pair_md5 = "abcdef0123456789abcdef0123456789"
    (sub_c / f"{pair_md5}.dat").write_bytes(b"full_payload")
    (sub_c / f"{pair_md5}_t.dat").write_bytes(b"thumb_payload")
    # Bump sub_c mtime so incremental refresh detects it cleanly
    st_c = sub_c.stat()
    os.utime(sub_c, ns=(st_c.st_atime_ns, st_c.st_mtime_ns + 2_000_000))

    full2, thumb2 = locator.locate([media_root], [pair_md5])
    assert full2 == sub_c / f"{pair_md5}.dat"
    assert thumb2 == sub_c / f"{pair_md5}_t.dat"
    scans_after_hit = locator.scan_count

    for _ in range(10):
        f_again, t_again = locator.locate([media_root], [pair_md5])
        assert f_again == full2
        assert t_again == thumb2
    assert locator.scan_count == scans_after_hit


async def test_db_watcher_account_switch_reset_and_inspector_query_bounds(tmp_path: Path) -> None:
    db_dir, media_root, m0, _m1, t_alice = _setup_multi_shard_dbs(tmp_path)
    # Add 40 messages into alice's table so we can verify viewport offset query LIMIT <= 25
    c = sqlite3.connect(str(m0))
    now_ts = int(time.time())
    for lid in range(2, 42):
        c.execute(
            f'INSERT INTO "{t_alice}" VALUES (?, ?, 1, ?, ?, ?, NULL)',
            (lid, 1000 + lid, now_ts, 1 if lid % 2 == 0 else 0, f"msg-{lid}"),
        )
    c.commit()
    c.close()

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        start_from_high_watermark=False,
        wait_backoff_s=[0.01, 0.02, 0.05],
        self_wxid="wxid_me",
        self_nickname="MeNick",
    )
    assert watcher.bootstrap_from_zero is True
    assert watcher.wait_backoff_s == (0.01, 0.02, 0.05)

    sql_log: list[str] = []
    orig_query = pool.query

    def _spy(db_rel: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        sql_log.append(sql)
        return orig_query(db_rel, sql, params)

    pool.query = _spy  # type: ignore[method-assign]
    try:
        # 1. Inspect by svr_id: MUST NOT use `CAST(` and viewport query MUST be bounded (`LIMIT ?`)
        target = watcher.inspect_target_message("wxid_alice", svr_id="1002")
        assert target is not None
        assert target["local_id"] == 2
        assert target["total_offset"] <= 25
        assert not any("CAST(" in s.upper() for s in sql_log)
        assert any("LIMIT ?" in s and "local_id > ?" in s and "SELECT *" not in s for s in sql_log)

        sql_log.clear()
        rev = watcher.inspect_revocable_message("wxid_alice", svr_id="1002", now_ts=now_ts + 5)
        assert rev is not None and rev["eligible"] is True
        assert rev["total_offset"] <= 25
        assert not any("CAST(" in s.upper() for s in sql_log)

        # 2. Populate account state and verify `set_media_root(..., reset_account=True)` clears it all
        watcher.get_contacts()
        watcher._session_unreads["wxid_alice"] = 3
        watcher._record_tail_state("message/message_0.db", t_alice, 2, "message.created", "text", "1002")
        watcher._record_media_index(
            {
                "msg_uid": "wxid_alice:2",
                "thread_id": "wxid_alice",
                "local_id": 2,
                "msg_type": "image",
                "media": {"md5": "a" * 32, "filename": "x.jpg", "mime": "image/jpeg"},
            },
            None,
            None,
        )
        assert watcher._contacts_cache
        assert watcher._session_unreads
        assert watcher._tail_row_states
        assert watcher._event_store.get_media_index_row("wxid_alice:2") is not None

        new_media = tmp_path / "wxid_other" / "msg"
        new_media.mkdir(parents=True)
        watcher.set_media_root(new_media, reset_account=True)
        assert watcher.media_root == new_media
        assert watcher.self_wxid == ""
        assert watcher.self_nickname == ""
        assert watcher._contacts_cache == {}
        assert watcher._session_unreads == {}
        assert watcher._tail_row_states == {}
        assert watcher._event_store.get_media_index_row("wxid_alice:2") is None

        # Smoke-check modular parser export parity
        parsed = parse_wcdb_message(
            {"local_id": 1, "local_type": 1, "message_content": "ok", "is_sender": 0},
            "wxid_alice",
        )
        assert parsed["event_type"] == "message.created"
        assert parsed["data"]["text"] == "ok"
    finally:
        await watcher.stop()
        pool.close()
