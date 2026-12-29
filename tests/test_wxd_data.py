"""Comprehensive unit tests for the wxd-data zero-injection WeChat 4.x data layer."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import sqlite3
import struct
from pathlib import Path

import pytest
import zstandard
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from wechat_box.dat_decrypt import (
    DEFAULT_V4_V1_AES_KEY,
    V4_MAGIC_V1,
    V4_MAGIC_V2,
    decrypt_dat_bytes,
    decrypt_dat_file,
    detect_media_mime,
    stream_decrypted_dat,
)
from wechat_box.db_watcher import DBWatcher
from wechat_box.key_extractor import (
    SQLCIPHER4_PAGE_SIZE,
    SQLCIPHER4_RESERVE_SIZE,
    SQLCIPHER4_SALT_SIZE,
    KeyExtractor,
    derive_sqlcipher4_hmac_key,
    derive_sqlcipher4_raw_key,
    parse_raw_key_literal,
    verify_sqlcipher4_page1,
    verify_sqlcipher4_page1_passphrase,
    xor_with_salt_cycle,
)
from wechat_box.parser import (
    extract_media_hints_from_packed_info,
    extract_protobuf_strings,
    parse_protobuf_fields,
    parse_wcdb_message,
)
from wechat_box.sqlcipher_pool import (
    WAL_MAGIC_LE,
    SQLCipherDecryptionError,
    SQLCipherPool,
    decompress_wcdb_field,
    decrypt_sqlcipher4_db_bytes,
    decrypt_sqlcipher4_db_file,
)

# ---------------------------------------------------------------------------
# Helpers for building real SQLCipher 4 multi-page DBs & protobuf fixtures
# ---------------------------------------------------------------------------


def _build_sqlite_with_reserve80(tmp_path: Path, name: str, populate_fn) -> bytes:
    """Create a genuine multi-page SQLite3 DB with `page_size=4096` and `reserved_space=80`."""
    db_path = tmp_path / name
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA page_size = 4096")
    conn.execute("CREATE TABLE _init(x)")
    conn.execute("DROP TABLE _init")
    conn.execute("VACUUM")
    conn.close()

    # Patch SQLite header byte 20 (reserved_space=80) & page 1 empty cell area (4016)
    raw = bytearray(db_path.read_bytes())
    assert len(raw) == 4096
    raw[20] = SQLCIPHER4_RESERVE_SIZE
    raw[105:107] = struct.pack(">H", SQLCIPHER4_PAGE_SIZE - SQLCIPHER4_RESERVE_SIZE)
    db_path.write_bytes(bytes(raw))

    conn = sqlite3.connect(db_path)
    populate_fn(conn)
    conn.commit()
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()
    return db_path.read_bytes()


def _encrypt_sqlcipher4_page(
    plain_page: bytes,
    pgno: int,
    raw_key_32b: bytes,
    salt_16b: bytes,
    mac_key: bytes,
    iv: bytes,
) -> bytes:
    assert len(plain_page) == SQLCIPHER4_PAGE_SIZE
    assert len(iv) == 16
    reserve_offset = SQLCIPHER4_PAGE_SIZE - SQLCIPHER4_RESERVE_SIZE
    payload_start = SQLCIPHER4_SALT_SIZE if pgno == 1 else 0
    plaintext = plain_page[payload_start:reserve_offset]

    cipher = Cipher(algorithms.AES(raw_key_32b), modes.CBC(iv))
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()

    mac_input = ciphertext + iv + struct.pack("<I", pgno)
    mac = hmac.new(mac_key, mac_input, hashlib.sha512).digest()

    prefix = salt_16b if pgno == 1 else b""
    page = prefix + ciphertext + iv + mac
    assert len(page) == SQLCIPHER4_PAGE_SIZE
    return page


def _encrypt_sqlcipher4_db(plain_sqlite: bytes, raw_key_32b: bytes, salt_16b: bytes) -> bytes:
    assert len(plain_sqlite) % SQLCIPHER4_PAGE_SIZE == 0
    mac_key = derive_sqlcipher4_hmac_key(raw_key_32b, salt_16b)
    pages: list[bytes] = []
    num_pages = len(plain_sqlite) // SQLCIPHER4_PAGE_SIZE
    for idx in range(num_pages):
        pgno = idx + 1
        iv = hashlib.sha256(salt_16b + struct.pack("<I", pgno)).digest()[:16]
        plain_page = plain_sqlite[idx * SQLCIPHER4_PAGE_SIZE : (idx + 1) * SQLCIPHER4_PAGE_SIZE]
        pages.append(_encrypt_sqlcipher4_page(plain_page, pgno, raw_key_32b, salt_16b, mac_key, iv))
    return b"".join(pages)


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _pb_varint(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _pb_bytes(field_num: int, raw: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def _pb_fixed32(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 5) + struct.pack("<I", val)


def _pb_fixed64(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 1) + struct.pack("<Q", val)


def _msg_table_name(thread_id: str) -> str:
    return f"Msg_{hashlib.md5(thread_id.encode('utf-8')).hexdigest()}"


# ---------------------------------------------------------------------------
# 1. SQLCipher 4 Page 1 Verification, KeyExtractor (/proc/<pid>/mem) & SQLCipherPool
# ---------------------------------------------------------------------------


def test_sqlcipher4_verify_and_decrypt_multipage_and_wal(tmp_path: Path) -> None:
    zctx = zstandard.ZstdCompressor()
    compressed_text = zctx.compress("你好，这是 WCDB Zstd 压缩消息！".encode())
    compressed_pb = zctx.compress(_pb_bytes(1, b"image/2026-12/sample.dat") + b"\x00\x01")

    def _populate(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, body TEXT, zbody BLOB, zpb BLOB)")
        for i in range(60):
            conn.execute(
                "INSERT INTO items VALUES (?, ?, ?, ?)",
                (i, f"row-{i}-" + ("x" * 180), compressed_text, compressed_pb),
            )

    plain_db = _build_sqlite_with_reserve80(tmp_path, "plain_src.db", _populate)
    assert len(plain_db) >= 3 * SQLCIPHER4_PAGE_SIZE  # genuinely multi-page

    salt = bytes.fromhex("0123456789abcdef1032547698badcfe")
    raw_key = bytes.fromhex("a1b2c3d4e5f60718293a4b5c6d7e8f90112233445566778899aabbccddeeff00")
    enc_db = _encrypt_sqlcipher4_db(plain_db, raw_key, salt)

    # Page 1 HMAC positive & negative verification
    assert verify_sqlcipher4_page1(enc_db[:4096], raw_key) is True
    wrong_key = bytes([raw_key[0] ^ 0xFF]) + raw_key[1:]
    assert verify_sqlcipher4_page1(enc_db[:4096], wrong_key) is False
    assert verify_sqlcipher4_page1(plain_db[:4096], raw_key) is False

    tampered = bytearray(enc_db[:4096])
    tampered[200] ^= 0x01
    assert verify_sqlcipher4_page1(bytes(tampered), raw_key) is False

    # Passphrase KDF verification
    passphrase = b"secret-wechat-pass"
    pw_key = derive_sqlcipher4_raw_key(passphrase, salt, kdf_iter=256000)
    pw_enc = _encrypt_sqlcipher4_db(plain_db, pw_key, salt)
    assert verify_sqlcipher4_page1_passphrase(pw_enc[:4096], passphrase) == pw_key
    assert verify_sqlcipher4_page1_passphrase(pw_enc[:4096], b"wrong-pass") is None

    # Pure-Python full multi-page decryption
    decrypted = decrypt_sqlcipher4_db_bytes(enc_db, raw_key)
    assert decrypted[:16] == b"SQLite format 3\x00"
    with pytest.raises(SQLCipherDecryptionError):
        decrypt_sqlcipher4_db_bytes(enc_db, wrong_key)

    # Verify SQLCipherPool queries + Zstd decompression
    db_storage = tmp_path / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    enc_path = db_storage / "message" / "message_0.db"
    enc_path.write_bytes(enc_db)

    pool = SQLCipherPool(
        db_storage,
        keys={"message/message_0.db": raw_key.hex()},
        prefer_native=False,
    )
    try:
        assert pool.list_databases() == ["message/message_0.db"]
        rows = pool.query("message/message_0.db", "SELECT COUNT(*) AS cnt FROM items")
        assert rows == [{"cnt": 60}]

        sample = pool.query("message/message_0.db", "SELECT body, zbody, zpb FROM items WHERE id = 5")[0]
        assert sample["body"].startswith("row-5-xxx")
        assert decompress_wcdb_field(sample["zbody"]) == "你好，这是 WCDB Zstd 压缩消息！"
        assert isinstance(decompress_wcdb_field(sample["zpb"]), bytes)
        assert decompress_wcdb_field(b"raw-non-zstd") == b"raw-non-zstd"
        assert decompress_wcdb_field("plain-str") == "plain-str"
        assert decompress_wcdb_field(None) is None

        # Test WAL overlay on encrypted SQLCipher 4 DB: add an updated page via synthetic WAL
        def _populate_updated(conn: sqlite3.Connection) -> None:
            _populate(conn)
            conn.execute("INSERT INTO items VALUES (999, 'wal-inserted-row', NULL, NULL)")

        plain_db_v2 = _build_sqlite_with_reserve80(tmp_path, "plain_src_v2.db", _populate_updated)
        mac_key = derive_sqlcipher4_hmac_key(raw_key, salt)
        wal_salt1, wal_salt2 = 0x11223344, 0x55667788
        wal_buf = bytearray(
            struct.pack(">IIIIIIII", WAL_MAGIC_LE, 3007000, SQLCIPHER4_PAGE_SIZE, 1, wal_salt1, wal_salt2, 0, 0)
        )
        total_pages_v2 = len(plain_db_v2) // SQLCIPHER4_PAGE_SIZE
        for idx in range(total_pages_v2):
            pgno = idx + 1
            p_v2 = plain_db_v2[idx * SQLCIPHER4_PAGE_SIZE : (idx + 1) * SQLCIPHER4_PAGE_SIZE]
            iv = hashlib.sha256(b"wal" + struct.pack("<I", pgno)).digest()[:16]
            enc_p = _encrypt_sqlcipher4_page(p_v2, pgno, raw_key, salt, mac_key, iv)
            commit_size = total_pages_v2 if pgno == total_pages_v2 else 0
            wal_buf.extend(struct.pack(">IIIIII", pgno, commit_size, wal_salt1, wal_salt2, 0, 0))
            wal_buf.extend(enc_p)

        wal_path = Path(f"{enc_path}-wal")
        wal_path.write_bytes(bytes(wal_buf))
        wal_rows = pool.query("message/message_0.db", "SELECT body FROM items WHERE id = 999")
        assert wal_rows == [{"body": "wal-inserted-row"}]

        # Direct streaming decrypt_sqlcipher4_db_file + WAL (including trailing uncommitted frame ignored)
        uncommitted_wal = bytearray(wal_buf)
        bogus_iv = hashlib.sha256(b"uncommitted").digest()[:16]
        bogus_page = _encrypt_sqlcipher4_page(
            b"\x00" * SQLCIPHER4_PAGE_SIZE, 2, raw_key, salt, mac_key, bogus_iv
        )
        uncommitted_wal.extend(struct.pack(">IIIIII", 2, 0, wal_salt1, wal_salt2, 0, 0))
        uncommitted_wal.extend(bogus_page)
        uncommitted_wal_path = tmp_path / "uncommitted.db-wal"
        uncommitted_wal_path.write_bytes(bytes(uncommitted_wal))

        streamed_out = tmp_path / "streamed_out.sqlite"
        decrypt_sqlcipher4_db_file(enc_path, streamed_out, raw_key, wal_path=uncommitted_wal_path)
        s_conn = sqlite3.connect(streamed_out)
        try:
            assert s_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert s_conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 61
            assert s_conn.execute("SELECT body FROM items WHERE id = 999").fetchone()[0] == "wal-inserted-row"
        finally:
            s_conn.close()

        # Streaming wrong-key must raise SQLCipherDecryptionError
        with pytest.raises(SQLCipherDecryptionError):
            decrypt_sqlcipher4_db_file(enc_path, tmp_path / "bad.sqlite", wrong_key)
    finally:
        pool.close()


def test_key_extractor_tier1_and_tier2_simulated_proc_mem(tmp_path: Path) -> None:
    db_storage = tmp_path / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "contact").mkdir(parents=True)
    (db_storage / "head_image").mkdir(parents=True)

    plain_template = _build_sqlite_with_reserve80(
        tmp_path,
        "tmpl.db",
        lambda c: c.execute("CREATE TABLE kv(k TEXT, v TEXT)"),
    )

    # DB 1: Tier 1A (99-byte Salt-XOR obfuscated x'<64hex><32hex>')
    salt1 = bytes.fromhex("101112131415161718191a1b1c1d1e1f")
    key1 = bytes.fromhex("00112233445566778899aabbccddeeff0123456789abcdef1032547698badcfe")
    (db_storage / "message" / "message_0.db").write_bytes(_encrypt_sqlcipher4_db(plain_template, key1, salt1))

    # DB 2: Tier 2A (inline 8-byte aligned CodecContext 32B raw key adjacent to 16B salt)
    salt2 = bytes.fromhex("202122232425262728292a2b2c2d2e2f")
    key2 = bytes.fromhex("fedcba9876543210ffeeddccbbaa99887766554433221100a5a55a5ac3c33c3c")
    (db_storage / "contact" / "contact.db").write_bytes(_encrypt_sqlcipher4_db(plain_template, key2, salt2))

    # DB 3: Tier 2B (CodecContext holding salt + 64-bit heap pointer to 32B raw key in another region)
    salt3 = bytes.fromhex("303132333435363738393a3b3c3d3e3f")
    key3 = bytes.fromhex("1234567890abcdef1234567890abcdef5566778899aabbccddeeff0011223344")
    (db_storage / "head_image" / "head_image.db").write_bytes(_encrypt_sqlcipher4_db(plain_template, key3, salt3))

    # Construct simulated /proc/4242/maps & /proc/4242/mem
    proc_root = tmp_path / "proc"
    pid_dir = proc_root / "4242"
    pid_dir.mkdir(parents=True)

    # Region 1: 0x00010000 - 0x00018000 (32 KiB heap)
    # Region 2: 0x00020000 - 0x00024000 (16 KiB anon holding pointed-to key3)
    mem_buf = bytearray(0x00024000)

    # Put Tier 1A Salt-XOR literal at 0x10200
    lit1 = f"x'{key1.hex()}{salt1.hex()}'".encode("ascii")
    assert len(lit1) == 99
    assert parse_raw_key_literal(lit1) == (key1, salt1)
    obf1 = xor_with_salt_cycle(lit1, salt1, start_phase=0)
    mem_buf[0x10200 : 0x10200 + 99] = obf1

    # Put Tier 2A inline CodecContext at 0x12000: [key2 (32B)] [padding (16B)] [salt2 (16B)]
    mem_buf[0x12000 : 0x12020] = key2
    mem_buf[0x12030 : 0x12040] = salt2

    # Put Tier 2B CodecContext at 0x14000: [salt3 (16B)] [ptr -> 0x20800 (8B)]
    key3_addr = 0x20800
    mem_buf[0x14000 : 0x14010] = salt3
    mem_buf[0x14018 : 0x14020] = struct.pack("<Q", key3_addr)
    mem_buf[key3_addr : key3_addr + 32] = key3

    (pid_dir / "mem").write_bytes(bytes(mem_buf))
    (pid_dir / "maps").write_text(
        "\n".join(
            [
                "00010000-00018000 rw-p 00000000 00:00 0 [heap]",
                "00018000-0001c000 r-xp 00000000 08:01 123 /usr/lib/libc.so.6",
                "00020000-00024000 rw-p 00000000 00:00 0 ",
                "7fff0000-7fff1000 r-xp 00000000 00:00 0 [vdso]",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cache_path = tmp_path / "cache" / "db_keys.json"
    extractor = KeyExtractor(db_storage, cache_path, proc_root=proc_root)
    recovered = extractor.extract_for_pid(4242)

    assert recovered == {
        "contact/contact.db": key2.hex(),
        "head_image/head_image.db": key3.hex(),
        "message/message_0.db": key1.hex(),
    }
    assert cache_path.exists()
    assert extractor.load_cached_keys() == recovered

    # Second call should satisfy everything from cache without even needing /proc/<pid>/mem
    (pid_dir / "mem").unlink()
    assert extractor.extract_for_pid(4242) == recovered


# ---------------------------------------------------------------------------
# 2. .dat V3 XOR & V4 AES-128-ECB + XOR + HTTP Byte-Range Streaming
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("plain", "xor_byte", "expected_mime"),
    [
        (b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x42" * 64 + b"\xff\xd9", 0x5A, "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n" + b"\x11" * 64, 0xA3, "image/png"),
        (b"GIF89a\x01\x00\x01\x00" + b"\x22" * 32 + b"\x00;", 0x37, "image/gif"),
        (b"RIFF\x24\x00\x00\x00WEBP" + b"VP8 " + b"\x33" * 32, 0xC9, "image/webp"),
        (b"BM\x46\x00\x00\x00\x00\x00\x00\x00\x36\x00\x00\x00" + b"\x44" * 20, 0x1F, "image/bmp"),
        (b"\x00\x00\x00\x18ftypmp42" + b"\x55" * 32, 0x7E, "video/mp4"),
    ],
)
def test_dat_v3_xor_auto_discovery_and_range_streaming(
    tmp_path: Path,
    plain: bytes,
    xor_byte: int,
    expected_mime: str,
) -> None:
    enc = bytes(b ^ xor_byte for b in plain)
    out, mime = decrypt_dat_bytes(enc)
    assert out == plain
    assert mime == expected_mime

    # Plaintext passthrough
    plain_out, plain_mime = decrypt_dat_bytes(plain)
    assert plain_out == plain
    assert plain_mime == expected_mime

    # File + Range streaming [start..end] inclusive
    dat_file = tmp_path / "sample_v3.dat"
    dat_file.write_bytes(enc)
    chunks, total, s_mime = stream_decrypted_dat(dat_file, start=5, end=24, chunk_size=7)
    assert total == len(plain)
    assert s_mime == expected_mime
    assert b"".join(chunks) == plain[5:25]


def test_dat_v4_aes_ecb_plus_xor_and_range_streaming(tmp_path: Path) -> None:
    # Build synthetic JPEG (> 200 bytes): AES head (64B) + raw middle (80B) + XOR tail (32B)
    aes_plain = b"\xff\xd8\xff\xe0" + bytes(range(60))
    middle_plain = b"MIDDLE_RAW_JPEG_DATA" * 4
    tail_plain = bytes(range(30)) + b"\xff\xd9"
    full_plain = aes_plain + middle_plain + tail_plain

    # V1 (default key) with exact 16-byte multiple aes_size and auto-inferred tail XOR key
    xor_byte = 0x6D
    cipher_v1 = Cipher(algorithms.AES(DEFAULT_V4_V1_AES_KEY), modes.ECB()).encryptor()
    aes_enc_v1 = cipher_v1.update(aes_plain) + cipher_v1.finalize()
    tail_enc = bytes(b ^ xor_byte for b in tail_plain)
    v4_v1_bytes = V4_MAGIC_V1 + struct.pack("<II", len(aes_plain), len(tail_plain)) + b"\x00" + aes_enc_v1 + middle_plain + tail_enc

    dec_v1, mime_v1 = decrypt_dat_bytes(v4_v1_bytes)
    assert dec_v1 == full_plain
    assert mime_v1 == "image/jpeg"

    # V2 (custom 16B key) with non-16-aligned aes_size (PKCS7 padded) + explicit xor_key
    custom_aes_key = b"0123456789abcdef"
    aes_plain_unaligned = b"\x89PNG\r\n\x1a\n" + b"A" * 29  # 37 bytes -> pad 11 bytes to 48
    pad_len = 16 - (len(aes_plain_unaligned) % 16)
    aes_padded = aes_plain_unaligned + bytes([pad_len] * pad_len)
    cipher_v2 = Cipher(algorithms.AES(custom_aes_key), modes.ECB()).encryptor()
    aes_enc_v2 = cipher_v2.update(aes_padded) + cipher_v2.finalize()
    tail_plain_v2 = b"TAIL_PNG_DATA" + b"IEND\xaeB`\x82"
    tail_enc_v2 = bytes(b ^ 0x4B for b in tail_plain_v2)
    full_plain_v2 = aes_plain_unaligned + middle_plain + tail_plain_v2
    v4_v2_bytes = (
        V4_MAGIC_V2
        + struct.pack("<II", len(aes_plain_unaligned), len(tail_plain_v2))
        + b"\x00"
        + aes_enc_v2
        + middle_plain
        + tail_enc_v2
    )

    dat_v2_file = tmp_path / "sample_v4_v2.dat"
    dat_v2_file.write_bytes(v4_v2_bytes)
    dec_v2, mime_v2 = decrypt_dat_file(dat_v2_file, xor_key=0x4B, aes_key=custom_aes_key)
    assert dec_v2 == full_plain_v2
    assert mime_v2 == "image/png"

    # Range slice across AES + middle + XOR boundary
    it, total_v2, s_mime_v2 = stream_decrypted_dat(
        dat_v2_file, start=10, end=129, xor_key=0x4B, aes_key=custom_aes_key, chunk_size=19
    )
    assert total_v2 == len(full_plain_v2)
    assert s_mime_v2 == "image/png"
    assert b"".join(it) == full_plain_v2[10:130]

    with pytest.raises(ValueError):
        stream_decrypted_dat(dat_v2_file, start=500, end=600, xor_key=0x4B, aes_key=custom_aes_key)


# ---------------------------------------------------------------------------
# 3. WeChat 4.x XML + Protobuf Message Parser
# ---------------------------------------------------------------------------


def test_protobuf_wire_reader() -> None:
    nested = _pb_bytes(1, b"FileStorage/Image/2026-12/abc.dat") + _pb_varint(2, 1024)
    blob = (
        _pb_varint(1, 300)
        + _pb_fixed64(2, 0x0102030405060708)
        + _pb_bytes(3, nested)
        + _pb_fixed32(4, 0xDEADBEEF)
    )
    fields = parse_protobuf_fields(blob)
    assert fields[1] == [300]
    assert fields[2] == [0x0102030405060708]
    assert fields[3] == [nested]
    assert fields[4] == [0xDEADBEEF]
    assert "FileStorage/Image/2026-12/abc.dat" in extract_protobuf_strings(blob)


def test_parser_all_wechat4_message_types() -> None:
    names = {
        "wxid_alice": "爱丽丝",
        "wxid_bob": "鲍勃",
        "wxid_me": "我自己",
    }
    resolver = names.get

    # 1. Text in group with sender prefix + Zstd + @ mentions
    zbody = zstandard.ZstdCompressor().compress(b"wxid_alice:\n@Bob hello group!")
    res_text = parse_wcdb_message(
        {
            "local_id": 10,
            "server_id": "10010",
            "local_type": 1,
            "create_time": 1735000001,
            "is_sender": 0,
            "message_content": zbody,
            "source": "<msgsource><atuserlist>wxid_bob,wxid_me</atuserlist></msgsource>",
        },
        "123456@chatroom",
        self_wxid="wxid_me",
        sender_name_resolver=resolver,
    )
    assert res_text["event_type"] == "message.created"
    d = res_text["data"]
    assert d["msg_uid"] == "123456@chatroom:10"
    assert d["is_group"] is True
    assert d["sender_id"] == "wxid_alice"
    assert d["sender_name"] == "爱丽丝"
    assert d["msg_type"] == "text"
    assert d["text"] == "@Bob hello group!"
    assert d["mentions"] == ["wxid_bob", "wxid_me"]

    # 3. Image with protobuf packed_info path hint
    pb_img = _pb_bytes(1, b"msg/attach/aabbccdd11223344556677889900aabb.dat")
    res_img = parse_wcdb_message(
        {
            "local_id": 11,
            "server_id": "10011",
            "local_type": 3,
            "create_time": 1735000002,
            "is_sender": 0,
            "message_content": '<msg><img md5="aabbccdd11223344556677889900aabb" hdlength="45000" cdnthumbwidth="320" cdnthumbheight="240" /></msg>',
            "packed_info_data": pb_img,
        },
        "wxid_alice",
        sender_name_resolver=resolver,
    )
    assert res_img["data"]["msg_type"] == "image"
    assert res_img["data"]["media"]["md5"] == "aabbccdd11223344556677889900aabb"
    assert res_img["data"]["media"]["width"] == 320
    assert "msg/attach/aabbccdd11223344556677889900aabb.dat" in res_img["media_hints"]["paths"]

    # 34. Voice (SILK)
    res_voice = parse_wcdb_message(
        {
            "local_id": 12,
            "server_id": "10012",
            "local_type": 34,
            "create_time": 1735000003,
            "is_sender": 0,
            "message_content": '<msg><voicemsg voicelength="4250" length="8192" voiceformat="4" /></msg>',
        },
        "wxid_alice",
    )
    assert res_voice["data"]["msg_type"] == "voice"
    assert res_voice["data"]["media"]["mime"] == "audio/silk"
    assert res_voice["data"]["media"]["duration_sec"] == 4.25

    # 42. Contact Card
    res_card = parse_wcdb_message(
        {
            "local_id": 13,
            "server_id": "10013",
            "local_type": 42,
            "create_time": 1735000004,
            "is_sender": 0,
            "message_content": '<msg username="gh_technews" alias="technews" nickname="科技早报" bigheadimgurl="https://img/a.jpg" certflag="24" />',
        },
        "wxid_alice",
    )
    assert res_card["data"]["msg_type"] == "card"
    assert res_card["data"]["card"]["wxid"] == "gh_technews"
    assert res_card["data"]["card"]["is_official"] is True

    # 43. Video
    res_video = parse_wcdb_message(
        {
            "local_id": 14,
            "server_id": "10014",
            "local_type": 43,
            "create_time": 1735000005,
            "is_sender": 0,
            "message_content": '<msg><videomsg length="2048000" playlength="15" md5="11223344556677889900aabbccddeeff" cdnthumbwidth="720" cdnthumbheight="1280" /></msg>',
        },
        "wxid_alice",
    )
    assert res_video["data"]["msg_type"] == "video"
    assert res_video["data"]["media"]["duration_sec"] == 15.0

    # 47. Animated Sticker
    res_sticker = parse_wcdb_message(
        {
            "local_id": 15,
            "server_id": "10015",
            "local_type": 47,
            "create_time": 1735000006,
            "is_sender": 0,
            "message_content": '<msg><emoji md5="deadbeef00112233445566778899aabb" len="65432" width="240" height="240" cdnurl="https://cdn/emoji.gif" /></msg>',
        },
        "wxid_alice",
    )
    assert res_sticker["data"]["msg_type"] == "sticker"
    assert res_sticker["data"]["media"]["md5"] == "deadbeef00112233445566778899aabb"

    # 48. Location
    res_loc = parse_wcdb_message(
        {
            "local_id": 16,
            "server_id": "10016",
            "local_type": 48,
            "create_time": 1735000007,
            "is_sender": 0,
            "message_content": '<msg><location x="31.2304" y="121.4737" scale="16" label="上海市黄浦区人民大道" poiname="人民广场" /></msg>',
        },
        "wxid_alice",
    )
    assert res_loc["data"]["msg_type"] == "location"
    assert res_loc["data"]["location"]["lat"] == pytest.approx(31.2304)
    assert res_loc["data"]["location"]["poi_name"] == "人民广场"

    # 49/6. File (using WeChat 4.x composite local_type = (6 << 32) | 49)
    res_file = parse_wcdb_message(
        {
            "local_id": 17,
            "server_id": "10017",
            "local_type": (6 << 32) | 49,
            "create_time": 1735000008,
            "is_sender": 0,
            "message_content": "<msg><appmsg><title>report.pdf</title><type>6</type><appattach><totallen>512000</totallen><fileext>pdf</fileext></appattach></appmsg></msg>",
        },
        "wxid_alice",
    )
    assert res_file["data"]["msg_type"] == "file"
    assert res_file["data"]["media"]["filename"] == "report.pdf"
    assert res_file["data"]["media"]["mime"] == "application/pdf"
    assert res_file["data"]["media"]["size"] == 512000

    # 49/57. Quote reply
    res_quote = parse_wcdb_message(
        {
            "local_id": 18,
            "server_id": "10018",
            "local_type": 49,
            "create_time": 1735000009,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><title>同意这个方案</title><type>57</type>"
                "<refermsg><type>1</type><svrid>10010</svrid><displayname>爱丽丝</displayname>"
                "<content>我们明天开会</content></refermsg></appmsg></msg>"
            ),
        },
        "wxid_alice",
    )
    assert res_quote["data"]["msg_type"] == "text"
    assert res_quote["data"]["text"] == "同意这个方案"
    assert res_quote["data"]["quote"] == {
        "svr_id": "10010",
        "sender_name": "爱丽丝",
        "type": "text",
        "text": "我们明天开会",
    }

    # 49/19. Nested Combined Chat History
    inner_record = (
        "&lt;recordinfo&gt;&lt;title&gt;群聊的聊天记录&lt;/title&gt;"
        "&lt;datalist&gt;"
        "&lt;dataitem datatype=&quot;1&quot;&gt;&lt;sourcename&gt;爱丽丝&lt;/sourcename&gt;"
        "&lt;sourcetime&gt;10:00&lt;/sourcetime&gt;&lt;datadesc&gt;第一条&lt;/datadesc&gt;&lt;/dataitem&gt;"
        "&lt;dataitem datatype=&quot;2&quot;&gt;&lt;sourcename&gt;鲍勃&lt;/sourcename&gt;"
        "&lt;sourcetime&gt;10:01&lt;/sourcetime&gt;&lt;datatitle&gt;图片&lt;/datatitle&gt;&lt;/dataitem&gt;"
        "&lt;/datalist&gt;&lt;/recordinfo&gt;"
    )
    res_hist = parse_wcdb_message(
        {
            "local_id": 19,
            "server_id": "10019",
            "local_type": 49,
            "create_time": 1735000010,
            "is_sender": 0,
            "message_content": f"<msg><appmsg><title>群聊的聊天记录</title><des>爱丽丝: 第一条</des><type>19</type><recorditem>{inner_record}</recorditem></appmsg></msg>",
        },
        "wxid_alice",
    )
    assert res_hist["data"]["msg_type"] == "chat_history"
    assert len(res_hist["data"]["chat_history"]["items"]) == 2
    assert res_hist["data"]["chat_history"]["items"][0] == {
        "sender": "爱丽丝",
        "time": "10:00",
        "type": "text",
        "content": "第一条",
    }
    assert res_hist["data"]["chat_history"]["items"][1]["type"] == "image"

    # 49/5. Link Cards: Official Account, Bilibili, Xiaohongshu (including unescaped '&' in URL!)
    for url, expected_app in (
        ("https://mp.weixin.qq.com/s?__biz=MzA&mid=123", "微信公众号"),
        ("https://b23.tv/BV1xx411c7mD?p=1&t=2", "哔哩哔哩"),
        ("https://xhslink.com/a/abc123", "小红书"),
    ):
        res_link = parse_wcdb_message(
            {
                "local_id": 20,
                "server_id": "10020",
                "local_type": 49,
                "create_time": 1735000011,
                "is_sender": 0,
                "message_content": f"<msg><appmsg><title>精彩内容</title><des>简介</des><type>5</type><url>{url}</url></appmsg></msg>",
            },
            "gh_news",
        )
        assert res_link["data"]["msg_type"] == "link"
        assert res_link["data"]["is_official_account"] is True
        assert res_link["data"]["link"]["app_name"] == expected_app
        assert res_link["data"]["link"]["url"] == url

    # 49/2000 Transfer & 49/2001 Red Packet
    res_tr = parse_wcdb_message(
        {
            "local_id": 21,
            "server_id": "10021",
            "local_type": 49,
            "create_time": 1735000012,
            "is_sender": 0,
            "message_content": "<msg><appmsg><type>2000</type><wcpayinfo><feedesc>￥88.00</feedesc><pay_memo>午饭</pay_memo></wcpayinfo></appmsg></msg>",
        },
        "wxid_alice",
    )
    assert res_tr["data"]["msg_type"] == "transfer"
    assert "￥88.00" in res_tr["data"]["text"]

    res_rp = parse_wcdb_message(
        {
            "local_id": 22,
            "server_id": "10022",
            "local_type": 49,
            "create_time": 1735000013,
            "is_sender": 0,
            "message_content": "<msg><appmsg><type>2001</type><wcpayinfo><sendertitle>恭喜发财</sendertitle></wcpayinfo></appmsg></msg>",
        },
        "wxid_alice",
    )
    assert res_rp["data"]["msg_type"] == "red_packet"
    assert "恭喜发财" in res_rp["data"]["text"]

    # 10002. Pat
    res_pat = parse_wcdb_message(
        {
            "local_id": 23,
            "server_id": "10023",
            "local_type": 10002,
            "create_time": 1735000014,
            "is_sender": 0,
            "message_content": '<sysmsg type="pat"><pat><template>"${wxid_alice}" 拍了拍 "${wxid_bob}" 的肩膀</template></pat></sysmsg>',
        },
        "123456@chatroom",
        sender_name_resolver=resolver,
    )
    assert res_pat["data"]["msg_type"] == "pat"
    assert res_pat["data"]["text"] == '"爱丽丝" 拍了拍 "鲍勃" 的肩膀'

    # 10002. Revoke -> message.revoked
    res_rev = parse_wcdb_message(
        {
            "local_id": 24,
            "server_id": "10024",
            "local_type": 10002,
            "create_time": 1735000015,
            "is_sender": 0,
            "message_content": '<sysmsg type="revokemsg"><revokemsg><newmsgid>10010</newmsgid><replacemsg>"爱丽丝"撤回了一条消息</replacemsg></revokemsg></sysmsg>',
        },
        "123456@chatroom",
    )
    assert res_rev["event_type"] == "message.revoked"
    assert res_rev["data"] == {
        "thread_id": "123456@chatroom",
        "svr_id": "10010",
        "local_id": 24,
        "replace_text": '"爱丽丝"撤回了一条消息',
    }


# ---------------------------------------------------------------------------
# 4. DBWatcher: Flood Guard, Media Backoff, Ring Buffer, Contacts & Outbound
# ---------------------------------------------------------------------------


def _setup_fixture_dbs(tmp_path: Path) -> tuple[Path, Path, Path]:
    db_storage = tmp_path / "xwechat_files" / "wxid_me" / "db_storage"
    media_root = tmp_path / "xwechat_files" / "wxid_me" / "msg"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "contact").mkdir(parents=True)
    (db_storage / "head_image").mkdir(parents=True)
    media_root.mkdir(parents=True)

    # contact.db
    c_conn = sqlite3.connect(db_storage / "contact" / "contact.db")
    c_conn.executescript(
        """
        CREATE TABLE contact (
            username TEXT PRIMARY KEY,
            alias TEXT,
            remark TEXT,
            nick_name TEXT,
            small_head_url TEXT,
            big_head_url TEXT
        );
        CREATE TABLE chatroom_member (
            room_id TEXT,
            wxid TEXT,
            nickname TEXT,
            display_name TEXT
        );
        """
    )
    c_conn.executemany(
        "INSERT INTO contact VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("wxid_alice", "alice_id", "小明", "Alice", "", "https://avatar/alice"),
            ("wxid_dup1", "", "同名备注", "王五", "", ""),
            ("wxid_dup2", "", "同名备注", "赵六", "", ""),
            ("wxid_nonunique", "", "", "王五", "", ""),
            ("999@chatroom", "", "研发大群", "Dev Group", "", ""),
            ("gh_daily", "", "", "每日精选", "", ""),
        ],
    )
    c_conn.executemany(
        "INSERT INTO chatroom_member VALUES (?, ?, ?, ?)",
        [
            ("999@chatroom", "wxid_alice", "Alice", "群内爱丽丝"),
            ("999@chatroom", "wxid_dup2", "赵六", "赵六"),
        ],
    )
    c_conn.commit()
    c_conn.close()

    # head_image.db
    h_conn = sqlite3.connect(db_storage / "head_image" / "head_image.db")
    h_conn.execute("CREATE TABLE head_image (username TEXT PRIMARY KEY, image_buffer BLOB)")
    h_conn.execute("INSERT INTO head_image VALUES (?, ?)", ("wxid_alice", b"\xff\xd8\xff\xe0AVATAR_JPG\xff\xd9"))
    h_conn.commit()
    h_conn.close()

    # message_0.db with pre-existing historical rows
    msg_db = db_storage / "message" / "message_0.db"
    m_conn = sqlite3.connect(msg_db)
    t_alice = _msg_table_name("wxid_alice")
    m_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    m_conn.execute("INSERT INTO Name2Id VALUES ('wxid_alice')")
    m_conn.execute("INSERT INTO Name2Id VALUES ('999@chatroom')")
    m_conn.execute(
        f"""
        CREATE TABLE "{t_alice}" (
            local_id INTEGER PRIMARY KEY,
            server_id TEXT,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content BLOB,
            packed_info_data BLOB,
            source TEXT
        )
        """
    )
    # Pre-existing history (local_id 1..3)
    for lid in (1, 2, 3):
        m_conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (?, ?, 1, ?, 0, ?, NULL, NULL)',
            (lid, str(5000 + lid), 1735000000 + lid, f"old-history-{lid}"),
        )
    m_conn.commit()
    m_conn.close()

    return db_storage, media_root, msg_db


async def test_db_watcher_flood_guard_media_backoff_and_outbound(tmp_path: Path) -> None:
    db_storage, media_root, msg_db = _setup_fixture_dbs(tmp_path)
    event_db = tmp_path / "events.db"
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        event_db,
        media_root=media_root,
        poll_interval=0.05,
        media_wait_timeout=0.6,
        max_events=100,
        bootstrap_from_zero=False,
        self_wxid="wxid_me",
        self_nickname="我自己",
    )

    try:
        # 1. First-login flood guard: historical rows 1..3 MUST be skipped!
        emitted = await watcher.poll_once()
        assert emitted == 0
        assert watcher.is_ready is True
        assert watcher.get_events_after(0) == []
        assert watcher.get_max_local_id("wxid_alice") == 3

        # 2. Contact resolution & disambiguation + group members + avatar
        contacts = watcher.get_contacts()
        assert len(contacts) == 6

        # Unique alias wins
        t_alice_target = watcher.resolve_contact_target("wxid_alice")
        assert t_alice_target is not None
        assert t_alice_target["search_term"] == "alice_id"
        assert "小明" in t_alice_target["expected_titles"]
        assert "Alice" in t_alice_target["expected_titles"]

        # Duplicate remark ("同名备注") & duplicate nickname ("王五") falls back to wxid!
        t_dup1 = watcher.resolve_contact_target("wxid_dup1")
        assert t_dup1 is not None
        assert t_dup1["search_term"] == "wxid_dup1"

        # Duplicate remark ("同名备注") but unique nickname ("赵六") picks unique nickname!
        t_dup2 = watcher.resolve_contact_target("wxid_dup2")
        assert t_dup2 is not None
        assert t_dup2["search_term"] == "赵六"

        # Group uses remark ("研发大群") and lists both remark & nickname in expected_titles
        t_group = watcher.resolve_contact_target("999@chatroom")
        assert t_group is not None
        assert t_group["is_group"] is True
        assert t_group["search_term"] == "研发大群"
        assert t_group["expected_titles"] == ["研发大群", "Dev Group"]

        members_info = watcher.get_group_members("999@chatroom")
        assert members_info is not None
        assert members_info["title"] == "研发大群"
        assert len(members_info["members"]) == 2
        assert members_info["members"][0]["display_name"] == "群内爱丽丝"

        avatar = watcher.get_avatar("wxid_alice")
        assert avatar is not None
        assert avatar[1] == "image/jpeg"
        assert avatar[0].startswith(b"\xff\xd8\xff")

        # 3. New text row + delayed media row (non-blocking media landing backoff!)
        t_alice = _msg_table_name("wxid_alice")
        md5_ok = "11112222333344445555666677778888"
        md5_missing = "99998888777766665555444433332222"

        # Create a thumb for the missing-full image so has_thumb=True on timeout
        (media_root / f"{md5_missing}_t.jpg").write_bytes(b"\xff\xd8\xff\xe0THUMB\xff\xd9")

        m_conn = sqlite3.connect(msg_db)
        m_conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (4, "5004", 3, 1735000010, 0, ?, NULL, NULL)',
            (f'<msg><img md5="{md5_ok}" length="1234" /></msg>',),
        )
        m_conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (5, "5005", 1, 1735000011, 0, "instant-text", NULL, NULL)'
        )
        m_conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (6, "5006", 3, 1735000012, 0, ?, NULL, NULL)',
            (f'<msg><img md5="{md5_missing}" length="99999" /></msg>',),
        )
        m_conn.commit()
        m_conn.close()

        # poll_once emits text immediately without waiting for delayed media!
        emitted_now = await watcher.poll_once()
        assert emitted_now == 1
        immediate_events = watcher.get_events_after(0)
        assert len(immediate_events) == 1
        assert immediate_events[0]["data"]["text"] == "instant-text"

        # Land the encrypted .dat file 120ms later; watcher backoff must detect & emit available=True
        await asyncio.sleep(0.12)
        jpg_plain = b"\xff\xd8\xff\xe0REAL_IMG_DATA\xff\xd9"
        dat_path = media_root / f"{md5_ok}.dat"
        dat_path.write_bytes(bytes(b ^ 0x55 for b in jpg_plain))

        # Wait for the landed image event via wait_for_events
        landed_batch = await watcher.wait_for_events(immediate_events[-1]["id"], timeout=2.0)
        assert any(e["data"]["local_id"] == 4 and e["data"]["media"]["available"] is True for e in landed_batch)

        media_info = watcher.resolve_media("wxid_alice:4", tier="full")
        assert media_info is not None
        assert media_info["is_dat"] is True
        assert media_info["path"] == dat_path

        # Wait for the missing-full image (local_id=6) to finish backoff timeout with has_thumb=True
        deadline_events = []
        last_id = landed_batch[-1]["id"]
        for _ in range(10):
            more = await watcher.wait_for_events(last_id, timeout=1.0)
            if more:
                deadline_events.extend(more)
                last_id = more[-1]["id"]
            if any(e["data"]["local_id"] == 6 for e in deadline_events):
                break
        missing_ev = next(e for e in deadline_events if e["data"]["local_id"] == 6)
        assert missing_ev["data"]["media"]["available"] is False
        assert missing_ev["data"]["media"]["has_thumb"] is True
        thumb_info = watcher.resolve_media("wxid_alice:6", tier="thumb")
        assert thumb_info is not None
        assert thumb_info["path"].name == f"{md5_missing}_t.jpg"

        # 4. Outbound confirmation: wait_for_outbound_message ignores is_sender=0 and catches is_sender=1
        cur_max = watcher.get_max_local_id("wxid_alice")
        assert cur_max == 6

        async def _delayed_outbound_write() -> None:
            await asyncio.sleep(0.1)
            c = sqlite3.connect(msg_db)
            # First an incoming row (must be ignored)
            c.execute(f'INSERT INTO "{t_alice}" VALUES (7, "5007", 1, 1735000020, 0, "inbound-noise", NULL, NULL)')
            # Then the real outbound row (is_sender=1)
            c.execute(f'INSERT INTO "{t_alice}" VALUES (8, "5008", 1, 1735000021, 1, "sent-from-ui", NULL, NULL)')
            c.commit()
            c.close()

        writer_task = asyncio.create_task(_delayed_outbound_write())
        confirmed = await watcher.wait_for_outbound_message("wxid_alice", after_local_id=cur_max, timeout=2.0)
        await writer_task
        assert confirmed == {
            "local_id": 8,
            "svr_id": "5008",
            "msg_uid": "wxid_alice:8",
        }

        # 5. Ring buffer pruning & cursor replay
        for i in range(130):
            watcher.emit_event("auth.changed", {"login_state": "online", "seq": i})
        all_remaining = watcher.get_events_after(0, limit=500)
        assert len(all_remaining) == 100  # capped at max_events=100
        assert all_remaining[-1]["data"]["seq"] == 129
    finally:
        await watcher.stop()
        pool.close()


async def test_db_watcher_bootstrap_from_zero(tmp_path: Path) -> None:
    db_storage, media_root, _msg_db = _setup_fixture_dbs(tmp_path)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events_zero.db",
        media_root=media_root,
        bootstrap_from_zero=True,
    )
    try:
        emitted = await watcher.poll_once()
        assert emitted == 3
        events = watcher.get_events_after(0)
        assert [e["data"]["text"] for e in events] == [
            "old-history-1",
            "old-history-2",
            "old-history-3",
        ]
    finally:
        await watcher.stop()
        pool.close()


async def test_db_watcher_auto_discovers_self_wxid_and_nickname(tmp_path: Path) -> None:
    # Case 1: Suffixed WeChat 4.x directory `<wxid>_<4hex>` matching contact.db entry
    db_storage1 = tmp_path / "xwechat_files" / "wxid_abc123_4f9a" / "db_storage"
    (db_storage1 / "contact").mkdir(parents=True)
    c1 = sqlite3.connect(db_storage1 / "contact" / "contact.db")
    c1.execute("CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, remark TEXT, nick_name TEXT)")
    c1.execute("INSERT INTO contact VALUES ('wxid_abc123', 'my_alias', '', '阿明')")
    c1.commit()
    c1.close()

    pool1 = SQLCipherPool(db_storage1)
    watcher1 = DBWatcher(pool1, tmp_path / "ev1.db")
    try:
        await watcher1.poll_once()
        assert watcher1.self_wxid == "wxid_abc123"
        assert watcher1.self_nickname == "阿明"
    finally:
        await watcher1.stop()
        pool1.close()

    # Case 2: Exact directory match `wxid_exact` in contact.db
    db_storage2 = tmp_path / "xwechat_files" / "wxid_exact" / "db_storage"
    (db_storage2 / "contact").mkdir(parents=True)
    c2 = sqlite3.connect(db_storage2 / "contact" / "contact.db")
    c2.execute("CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, remark TEXT, nick_name TEXT)")
    c2.execute("INSERT INTO contact VALUES ('wxid_exact', '', '', '测试本人')")
    c2.commit()
    c2.close()

    pool2 = SQLCipherPool(db_storage2)
    watcher2 = DBWatcher(pool2, tmp_path / "ev2.db")
    try:
        await watcher2.poll_once()
        assert watcher2.self_wxid == "wxid_exact"
        assert watcher2.self_nickname == "测试本人"
    finally:
        await watcher2.stop()
        pool2.close()

    # Case 3: Suffixed directory `wxid_lonely99_a1b2` when self is NOT in contact.db
    db_storage3 = tmp_path / "xwechat_files" / "wxid_lonely99_a1b2" / "db_storage"
    (db_storage3 / "contact").mkdir(parents=True)
    c3 = sqlite3.connect(db_storage3 / "contact" / "contact.db")
    c3.execute("CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, remark TEXT, nick_name TEXT)")
    c3.execute("INSERT INTO contact VALUES ('wxid_other', '', '', '其他人')")
    c3.commit()
    c3.close()

    pool3 = SQLCipherPool(db_storage3)
    watcher3 = DBWatcher(pool3, tmp_path / "ev3.db")
    try:
        await watcher3.poll_once()
        assert watcher3.self_wxid == "wxid_lonely99"
        assert watcher3.self_nickname == ""
    finally:
        await watcher3.stop()
        pool3.close()


async def test_parser_payment_claimable_metadata_and_watcher_claim_confirm(tmp_path: Path) -> None:
    # 1. 1v1 incoming pending transfer (paysubtype=1) -> claimable=True
    tr_in = parse_wcdb_message(
        {
            "local_id": 50,
            "server_id": "50050",
            "local_type": (2000 << 32) | 49,
            "create_time": 1735000500,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>2000</type><title>微信转账</title>"
                "<wcpayinfo><paysubtype>1</paysubtype><feedesc>￥88.00</feedesc>"
                "<pay_memo>午餐AA</pay_memo><transcationid>tx_abc_01</transcationid></wcpayinfo>"
                "</appmsg></msg>"
            ),
        },
        "wxid_alice",
    )["data"]
    assert tr_in["msg_type"] == "transfer"
    assert tr_in["payment"]["claimable"] is True
    assert tr_in["payment"]["paysubtype"] == 1
    assert tr_in["payment"]["feedesc"] == "￥88.00"
    assert tr_in["payment"]["transfer_id"] == "tx_abc_01"

    # 2. 1v1 transfer receipt (paysubtype=3, already accepted) -> claimable=False!
    tr_done = parse_wcdb_message(
        {
            "local_id": 51,
            "server_id": "50051",
            "local_type": (2000 << 32) | 49,
            "create_time": 1735000501,
            "is_sender": 1,
            "message_content": (
                "<msg><appmsg><type>2000</type><title>微信转账</title>"
                "<wcpayinfo><paysubtype>3</paysubtype><feedesc>￥88.00</feedesc></wcpayinfo>"
                "</appmsg></msg>"
            ),
        },
        "wxid_alice",
    )["data"]
    assert tr_done["payment"]["claimable"] is False
    assert tr_done["payment"]["paysubtype"] == 3

    # 3. 1v1 incoming red packet -> claimable=True; Group red packet -> claimable=False!
    rp_dm = parse_wcdb_message(
        {
            "local_id": 52,
            "server_id": "50052",
            "local_type": (2001 << 32) | 49,
            "create_time": 1735000502,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>2001</type><title>微信红包</title>"
                "<wcpayinfo><sendertitle>大吉大利</sendertitle></wcpayinfo></appmsg></msg>"
            ),
        },
        "wxid_alice",
    )["data"]
    assert rp_dm["payment"]["claimable"] is True
    assert rp_dm["payment"]["title"] == "大吉大利"

    rp_grp = parse_wcdb_message(
        {
            "local_id": 53,
            "server_id": "50053",
            "local_type": (2001 << 32) | 49,
            "create_time": 1735000503,
            "is_sender": 0,
            "message_content": (
                "wxid_bob:\n<msg><appmsg><type>2001</type><title>微信红包</title>"
                "<wcpayinfo><sendertitle>群红包</sendertitle></wcpayinfo></appmsg></msg>"
            ),
        },
        "998877@chatroom",
    )["data"]
    assert rp_grp["payment"]["claimable"] is False

    # 4. DBWatcher.wait_for_payment_claim detects paysubtype=3 transfer receipt & 10000 red-packet notice
    import hashlib

    db_storage = tmp_path / "xwechat_files" / "wxid_me" / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    msg_db = db_storage / "message" / "message_0.db"
    t_alice = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"
    conn = sqlite3.connect(msg_db)
    conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    conn.execute("INSERT INTO Name2Id VALUES ('wxid_alice')")
    conn.execute(
        f'CREATE TABLE "{t_alice}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, '
        "create_time INTEGER, is_sender INTEGER, message_content BLOB)"
    )
    conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (10, "70010", 49, 1735000600, 1, ?)',
        (
            "<msg><appmsg><type>2000</type><wcpayinfo><paysubtype>3</paysubtype>"
            "<feedesc>￥88.00</feedesc></wcpayinfo></appmsg></msg>",
        ),
    )
    conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (11, "70011", 10000, 1735000605, 0, "你领取了Alice的红包")'
    )
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "pay_ev.db", poll_interval=0.05)
    try:
        hit_tr = await watcher.wait_for_payment_claim("wxid_alice", 9, kind="transfer", timeout=0.5)
        assert hit_tr is not None and hit_tr["confirmed"] is True and hit_tr["local_id"] == 10

        hit_rp = await watcher.wait_for_payment_claim("wxid_alice", 10, kind="red_packet", timeout=0.5)
        assert hit_rp is not None and hit_rp["confirmed"] is True and "领取了" in hit_rp["summary"]
    finally:
        await watcher.stop()
        pool.close()


async def test_db_watcher_inspect_revocable_message_and_wait_confirm(tmp_path: Path) -> None:
    import hashlib

    now_ts = 1735010000
    db_storage = tmp_path / "xwechat_files" / "wxid_me" / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    msg_db = db_storage / "message" / "message_0.db"
    t_alice = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"

    conn = sqlite3.connect(msg_db)
    conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    conn.execute("INSERT INTO Name2Id VALUES ('wxid_alice')")
    conn.execute(
        f'CREATE TABLE "{t_alice}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, '
        "create_time INTEGER, is_sender INTEGER, message_content BLOB)"
    )
    # 1. Incoming message from Alice (is_sender=0) -> not_sender
    conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (1, "80001", 1, ?, 0, "hello from alice")',
        (now_ts - 10,),
    )
    # 2. Self-sent transfer (49/2000, is_sender=1) -> unsupported_type
    conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (2, "80002", 49, ?, 1, ?)',
        (
            now_ts - 15,
            "<msg><appmsg><type>2000</type><wcpayinfo><paysubtype>1</paysubtype><feedesc>￥10.00</feedesc></wcpayinfo></appmsg></msg>",
        ),
    )
    # 3. Self-sent normal text message 130s old (> 120s) -> expired
    conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (3, "80003", 1, ?, 1, "too old text")',
        (now_ts - 130,),
    )
    # 4. Self-sent file attachment 3600s old (<= 10800s / 3h window) -> eligible!
    conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (4, "80004", ?, ?, 1, ?)',
        (
            (6 << 32) | 49,
            now_ts - 3600,
            "<msg><appmsg><title>spec.pdf</title><type>6</type><appattach><totallen>1024</totallen><fileext>pdf</fileext></appattach></appmsg></msg>",
        ),
    )
    # 5. Self-sent text 30s old, followed by 2 incoming replies (is_sender=0) and 1 newer self-sent message (is_sender=1)
    conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (5, "80005", 1, ?, 1, "发错了撤回我")',
        (now_ts - 30,),
    )
    conn.execute(f'INSERT INTO "{t_alice}" VALUES (6, "80006", 1, ?, 0, "bob reply 1")', (now_ts - 20,))
    conn.execute(f'INSERT INTO "{t_alice}" VALUES (7, "80007", 1, ?, 0, "bob reply 2")', (now_ts - 10,))
    conn.execute(f'INSERT INTO "{t_alice}" VALUES (8, "80008", 1, ?, 1, "更晚的一条自发消息")', (now_ts - 5,))
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "rev_ev.db", poll_interval=0.05)
    try:
        r_in = watcher.inspect_revocable_message("wxid_alice", svr_id="80001", now_ts=now_ts)
        assert r_in is not None and r_in["eligible"] is False and r_in["reason"] == "not_sender"

        r_pay = watcher.inspect_revocable_message("wxid_alice", msg_uid="wxid_alice:2", now_ts=now_ts)
        assert r_pay is not None and r_pay["eligible"] is False and r_pay["reason"] == "unsupported_type"

        r_exp = watcher.inspect_revocable_message("wxid_alice", svr_id="80003", now_ts=now_ts)
        assert r_exp is not None and r_exp["eligible"] is False and r_exp["reason"] == "expired"

        r_file = watcher.inspect_revocable_message("wxid_alice", svr_id="80004", now_ts=now_ts)
        assert r_file is not None and r_file["eligible"] is True and r_file["msg_type"] == "file"

        r_ok = watcher.inspect_revocable_message("wxid_alice", msg_uid="wxid_alice:5", svr_id="80005", now_ts=now_ts)
        assert r_ok is not None and r_ok["eligible"] is True
        assert r_ok["local_id"] == 5
        assert r_ok["svr_id"] == "80005"
        assert r_ok["text"] == "发错了撤回我"
        assert r_ok["outbound_offset"] == 1
        assert r_ok["total_offset"] == 3

        # Confirm A: in-place mutation of row local_id=5 to local_type=10000 ("你撤回了一条消息")
        c2 = sqlite3.connect(msg_db)
        c2.execute(
            f'UPDATE "{t_alice}" SET local_type = 10000, message_content = "你撤回了一条消息" WHERE local_id = 5'
        )
        c2.commit()
        c2.close()
        hit_inplace = await watcher.wait_for_revoke_confirm("wxid_alice", 5, 8, svr_id="80005", timeout=0.5)
        assert hit_inplace is not None and hit_inplace["confirmed"] is True

        # Confirm B: new 10002 <revokemsg> row inserted after local_id=8 for row 8
        c3 = sqlite3.connect(msg_db)
        c3.execute(
            f'INSERT INTO "{t_alice}" VALUES (9, "80009", 10002, ?, 1, ?)',
            (
                now_ts,
                '<sysmsg type="revokemsg"><revokemsg><newmsgid>80008</newmsgid><replacemsg>你撤回了一条消息</replacemsg></revokemsg></sysmsg>',
            ),
        )
        c3.commit()
        c3.close()
        hit_new = await watcher.wait_for_revoke_confirm("wxid_alice", 8, 8, svr_id="80008", timeout=0.5)
        assert hit_new is not None and hit_new["confirmed"] is True
    finally:
        await watcher.stop()
        pool.close()


# ---------------------------------------------------------------------------
# 5. Category B: WXGF Dat Decryptor, Rich WCDB Parser & Cross-DB Mutations
# ---------------------------------------------------------------------------


def test_dat_decrypt_wxgf_pdf_zip_wav_ogg_detection() -> None:
    # 1. WeChat WXGF container XORed with V3 1-byte key 0xA7
    wxgf_plain = b"wxgf\x10\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x18ftyphevc"
    wxgf_enc = bytes(b ^ 0xA7 for b in wxgf_plain)
    dec_wxgf, mime_wxgf = decrypt_dat_bytes(wxgf_enc)
    assert dec_wxgf == wxgf_plain
    assert mime_wxgf == "image/wxgf"

    # 2. PDF XORed with V3 1-byte key 0x3C
    pdf_plain = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
    pdf_enc = bytes(b ^ 0x3C for b in pdf_plain)
    dec_pdf, mime_pdf = decrypt_dat_bytes(pdf_enc)
    assert dec_pdf == pdf_plain
    assert mime_pdf == "application/pdf"

    # 3. Direct magic MIME detection for ZIP, WAV, and OGG
    assert detect_media_mime(b"PK\x03\x04\x14\x00\x00\x00archive") == "application/zip"
    assert detect_media_mime(b"RIFF\x24\x00\x00\x00WAVEfmt ") == "audio/wav"
    assert detect_media_mime(b"OggS\x00\x02\x00\x00\x00\x00opus") == "audio/ogg"


def test_parser_category_b_rich_types_and_subtypes() -> None:
    names = {
        "wxid_alice": "爱丽丝",
        "wxid_bob": "鲍勃",
        "wxid_charlie": "查理",
    }
    def resolver(wxid: str) -> str:
        return names.get(wxid, wxid)

    # 1. Type 50 VoIP voice & video call records (XML + Protobuf bubble fallback)
    voip_voice = parse_wcdb_message(
        {
            "local_id": 101,
            "server_id": "90101",
            "local_type": 50,
            "create_time": 1735020001,
            "is_sender": 0,
            "message_content": "<msg><VoIPBubbleMsg><msg>通话时长 12:34</msg><room_type>1</room_type></VoIPBubbleMsg></msg>",
        },
        "wxid_alice",
    )["data"]
    assert voip_voice["msg_type"] == "call"
    assert voip_voice["call"] == {
        "media": "voice",
        "text": "通话时长 12:34",
        "duration_text": "12:34",
        "status": "completed",
    }

    voip_video = parse_wcdb_message(
        {
            "local_id": 102,
            "server_id": "90102",
            "local_type": 50,
            "create_time": 1735020002,
            "is_sender": 1,
            "message_content": "<voipinvitemsg><invitetype>0</invitetype><status>2</status></voipinvitemsg>",
        },
        "wxid_alice",
    )["data"]
    assert voip_video["msg_type"] == "call"
    assert voip_video["call"]["media"] == "video"
    assert voip_video["call"]["text"] == "已取消"

    pb_text = "聊天时长 05:20".encode()
    pb_voip = b"\x0a" + bytes([len(pb_text)]) + pb_text
    voip_pb = parse_wcdb_message(
        {
            "local_id": 103,
            "server_id": "90103",
            "local_type": 50,
            "create_time": 1735020003,
            "is_sender": 0,
            "message_content": pb_voip,
        },
        "wxid_alice",
    )["data"]
    assert voip_pb["msg_type"] == "call"
    assert voip_pb["call"]["text"] == "聊天时长 05:20"

    # 2. Type 62 Short Video
    sv = parse_wcdb_message(
        {
            "local_id": 104,
            "server_id": "90104",
            "local_type": 62,
            "create_time": 1735020004,
            "is_sender": 0,
            "message_content": '<msg><videomsg md5="abcd1234" playlength="8" length="45678" /></msg>',
        },
        "wxid_alice",
    )["data"]
    assert sv["msg_type"] == "video"
    assert sv["media"]["duration_sec"] == 8

    # 3. Extended Contact Cards: Type 66 WeCom (@openim), Type 67 Kefu, 49/50 Channels card
    wecom_card = parse_wcdb_message(
        {
            "local_id": 105,
            "server_id": "90105",
            "local_type": 66,
            "create_time": 1735020005,
            "is_sender": 0,
            "message_content": (
                '<msg username="wm_user@openim" nickname="张经理" province="广东" city="深圳" '
                'sign="专注企业服务" bigheadimgurl="https://wx.qlogo.cn/wecom.jpg" '
                'openimdesc="腾讯科技" />'
            ),
        },
        "wxid_alice",
    )["data"]
    assert wecom_card["msg_type"] == "card"
    assert wecom_card["card"]["card_kind"] == "wecom"
    assert wecom_card["card"]["organization"] == "腾讯科技"
    assert wecom_card["card"]["region"] == "广东 深圳"
    assert wecom_card["card"]["signature"] == "专注企业服务"
    assert wecom_card["card"]["avatar_url"] == "https://wx.qlogo.cn/wecom.jpg"

    kefu_card = parse_wcdb_message(
        {
            "local_id": 106,
            "server_id": "90106",
            "local_type": 67,
            "create_time": 1735020006,
            "is_sender": 0,
            "message_content": '<msg username="kf_001@kefu.openim" nickname="官方客服" />',
        },
        "wxid_alice",
    )["data"]
    assert kefu_card["card"]["card_kind"] == "kefu"

    ch_card = parse_wcdb_message(
        {
            "local_id": 107,
            "server_id": "90107",
            "local_type": (50 << 32) | 49,
            "create_time": 1735020007,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>50</type><title>极客视频号</title>"
                "<finderNameCard><username>v2_finder_01</username><nickname>极客公园</nickname>"
                "<auth_job>科技媒体官方账号</auth_job><headUrl>https://wx.qlogo.cn/ch.jpg</headUrl>"
                "</finderNameCard></appmsg></msg>"
            ),
        },
        "wxid_alice",
    )["data"]
    assert ch_card["msg_type"] == "card"
    assert ch_card["card"]["card_kind"] == "channels"
    assert ch_card["card"]["nickname"] == "极客公园"
    assert ch_card["card"]["cert_info"] == "科技媒体官方账号"

    # 4. Type 47 Sticker CDN metadata & 49/8 Shared App Sticker
    st47 = parse_wcdb_message(
        {
            "local_id": 108,
            "server_id": "90108",
            "local_type": 47,
            "create_time": 1735020008,
            "is_sender": 0,
            "message_content": (
                '<msg><emoji md5="e1e2e3e4" cdnurl="http://emoji.qpic.cn/wx_emoji/1" '
                'aeskey="aes_123" productid="com.tencent. yellow" width="240" height="240" /></msg>'
            ),
        },
        "wxid_alice",
    )["data"]
    assert st47["msg_type"] == "sticker"
    assert st47["media"]["cdn_url"] == "http://emoji.qpic.cn/wx_emoji/1"
    assert st47["media"]["aes_key"] == "aes_123"
    assert st47["media"]["product_id"] == "com.tencent. yellow"

    st49_8 = parse_wcdb_message(
        {
            "local_id": 109,
            "server_id": "90109",
            "local_type": (8 << 32) | 49,
            "create_time": 1735020009,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>8</type><title>[表情]</title>"
                "<appattach><emoticonmd5>aabbccdd1122</emoticonmd5><totallen>20480</totallen></appattach>"
                "</appmsg></msg>"
            ),
        },
        "wxid_alice",
    )["data"]
    assert st49_8["msg_type"] == "sticker"
    assert st49_8["media"]["md5"] == "aabbccdd1122"

    # 5. 49/51 Video Channels Post & 49/63 Channels Live
    ch_post = parse_wcdb_message(
        {
            "local_id": 110,
            "server_id": "90110",
            "local_type": (51 << 32) | 49,
            "create_time": 1735020010,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>51</type><finderFeed><nickname>航拍中国</nickname>"
                "<desc>壮美山河延时摄影</desc><mediaList><media>"
                "<thumbUrl>https://finder.qpic.cn/cover1.jpg</thumbUrl>"
                "<videoPlayDuration>125</videoPlayDuration></media></mediaList>"
                "</finderFeed></appmsg></msg>"
            ),
        },
        "wxid_alice",
    )["data"]
    assert ch_post["msg_type"] == "channels"
    assert ch_post["channels"]["author"] == "航拍中国"
    assert ch_post["channels"]["title"] == "壮美山河延时摄影"
    assert ch_post["channels"]["duration_sec"] == pytest.approx(125.0)
    assert ch_post["channels"]["thumb_url"] == "https://finder.qpic.cn/cover1.jpg"

    ch_live = parse_wcdb_message(
        {
            "local_id": 111,
            "server_id": "90111",
            "local_type": (63 << 32) | 49,
            "create_time": 1735020011,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>63</type><finderLive><nickname>央视新闻</nickname>"
                "<desc>神舟发射直播</desc><liveStatus>1</liveStatus>"
                "<coverUrl>https://finder.qpic.cn/live.jpg</coverUrl></finderLive></appmsg></msg>"
            ),
        },
        "wxid_alice",
    )["data"]
    assert ch_live["msg_type"] == "channels_live"
    assert ch_live["channels"]["host"] == "央视新闻"
    assert ch_live["channels"]["live_status"] == "live"

    # 6. 49/53 Group Solitaire, 49/87 Announcement, 49/24 Note, 49/17 Location Sharing, 49/62 Pat, 49/2002 Split Bill
    solitaire = parse_wcdb_message(
        {
            "local_id": 112,
            "server_id": "90112",
            "local_type": (53 << 32) | 49,
            "create_time": 1735020012,
            "is_sender": 0,
            "message_content": "<msg><appmsg><type>53</type><title>#接龙\n周末羽毛球报名\n1. 爱丽丝\n2. 鲍勃</title></appmsg></msg>",
        },
        "123@chatroom",
    )["data"]
    assert solitaire["msg_type"] == "group_note"
    assert solitaire["note"]["title"] == "周末羽毛球报名"
    assert solitaire["note"]["entries"] == ["1. 爱丽丝", "2. 鲍勃"]

    ann = parse_wcdb_message(
        {
            "local_id": 113,
            "server_id": "90113",
            "local_type": (87 << 32) | 49,
            "create_time": 1735020013,
            "is_sender": 0,
            "message_content": "<msg><appmsg><type>87</type><textannouncement>全体成员：周五下午三点发布新版本</textannouncement></appmsg></msg>",
        },
        "123@chatroom",
    )["data"]
    assert ann["msg_type"] == "group_announcement"
    assert "周五下午三点" in ann["note"]["text"]

    note_record = (
        "&lt;recordinfo&gt;&lt;datalist&gt;"
        "&lt;dataitem datatype=&quot;1&quot;&gt;&lt;datadesc&gt;会议纪要第一段&lt;/datadesc&gt;&lt;/dataitem&gt;"
        "&lt;dataitem datatype=&quot;2&quot;&gt;&lt;datatitle&gt;白板照片&lt;/datatitle&gt;&lt;/dataitem&gt;"
        "&lt;/datalist&gt;&lt;/recordinfo&gt;"
    )
    fav_note = parse_wcdb_message(
        {
            "local_id": 114,
            "server_id": "90114",
            "local_type": (24 << 32) | 49,
            "create_time": 1735020014,
            "is_sender": 0,
            "message_content": f"<msg><appmsg><type>24</type><title>架构评审笔记</title><recorditem>{note_record}</recorditem></appmsg></msg>",
        },
        "wxid_alice",
    )["data"]
    assert fav_note["msg_type"] == "note"
    assert fav_note["note"]["media_count"] == 1
    assert "会议纪要第一段" in fav_note["note"]["excerpt"]

    loc_share = parse_wcdb_message(
        {
            "local_id": 115,
            "server_id": "90115",
            "local_type": (17 << 32) | 49,
            "create_time": 1735020015,
            "is_sender": 0,
            "message_content": "<msg><appmsg><type>17</type><title>我发起了位置共享</title></appmsg></msg>",
        },
        "wxid_alice",
    )["data"]
    assert loc_share["msg_type"] == "location_sharing"

    pat62 = parse_wcdb_message(
        {
            "local_id": 116,
            "server_id": "90116",
            "local_type": (62 << 32) | 49,
            "create_time": 1735020016,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>62</type><patMsg><records><record>"
                "<templete>${wxid_alice} 拍了拍 ${wxid_bob} 的脑袋</templete>"
                "</record></records></patMsg></appmsg></msg>"
            ),
        },
        "123@chatroom",
        sender_name_resolver=resolver,
    )["data"]
    assert pat62["msg_type"] == "pat"
    assert pat62["text"] == "爱丽丝 拍了拍 鲍勃 的脑袋"

    split_bill = parse_wcdb_message(
        {
            "local_id": 117,
            "server_id": "90117",
            "local_type": (2002 << 32) | 49,
            "create_time": 1735020017,
            "is_sender": 0,
            "message_content": "<msg><appmsg><type>2002</type><title>群收款：聚餐人均 ￥60</title></appmsg></msg>",
        },
        "123@chatroom",
    )["data"]
    assert split_bill["msg_type"] == "split_bill"

    # 7. 49/74 & 49/131 upload-in-progress ignored vs 49/130 file variant
    uploading = parse_wcdb_message(
        {
            "local_id": 118,
            "server_id": "0",
            "local_type": (74 << 32) | 49,
            "create_time": 1735020018,
            "is_sender": 1,
            "message_content": "<msg><appmsg><type>74</type><title>draft.zip</title></appmsg></msg>",
        },
        "wxid_alice",
    )
    assert uploading["event_type"] == "message.ignored"

    file130 = parse_wcdb_message(
        {
            "local_id": 119,
            "server_id": "90119",
            "local_type": (130 << 32) | 49,
            "create_time": 1735020019,
            "is_sender": 0,
            "message_content": "<msg><appmsg><type>130</type><title>slides.pptx</title><appattach><totallen>4096</totallen><fileext>pptx</fileext></appattach></appmsg></msg>",
        },
        "wxid_alice",
    )["data"]
    assert file130["msg_type"] == "file"
    assert file130["media"]["filename"] == "slides.pptx"

    # 8. Multi-article OA push (<mmreader><category><item>), Service Notification (<template_detail>), Mini Program (<weappinfo>)
    oa_multi = parse_wcdb_message(
        {
            "local_id": 120,
            "server_id": "90120",
            "local_type": (5 << 32) | 49,
            "create_time": 1735020020,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>5</type><title>头条：Linux 7.0 发布</title>"
                "<url>https://mp.weixin.qq.com/s/lead_post</url>"
                "<mmreader><publisher><nickname>内核观察</nickname></publisher>"
                "<category count=\"2\">"
                "<item><title>头条：Linux 7.0 发布</title><url>https://mp.weixin.qq.com/s/lead_post</url><cover>https://mmbiz.qpic.cn/1.jpg</cover><digest>重大更新</digest></item>"
                "<item><title>次条：Rust 驱动生态盘点</title><url>https://mp.weixin.qq.com/s/second_post</url><digest>副篇摘要</digest></item>"
                "</category></mmreader></appmsg></msg>"
            ),
        },
        "gh_kernel",
    )["data"]
    assert oa_multi["msg_type"] == "link"
    assert oa_multi["link"]["source_name"] == "内核观察"
    assert oa_multi["link"]["thumb_url"] == "https://mmbiz.qpic.cn/1.jpg"
    assert len(oa_multi["link"]["articles"]) == 2
    assert oa_multi["link"]["articles"][1]["title"] == "次条：Rust 驱动生态盘点"

    svc_notif = parse_wcdb_message(
        {
            "local_id": 121,
            "server_id": "90121",
            "local_type": (5 << 32) | 49,
            "create_time": 1735020021,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>5</type><title>支付成功通知</title><url>https://pay.weixin.qq.com/detail/1</url>"
                "<sourcedisplayname>微信支付</sourcedisplayname>"
                "<mmreader><template_header><title>微信支付凭证</title></template_header>"
                "<template_detail><line_content>"
                "<topline><key><word>付款金额</word></key><value><word>￥128.00</word></value></topline>"
                "<lines><line><key><word>收款商户</word></key><value><word>星巴克咖啡</word></value></line></lines>"
                "</line_content></template_detail></mmreader></appmsg></msg>"
            ),
        },
        "gh_wxpay",
    )["data"]
    assert svc_notif["msg_type"] == "template_notification"
    assert svc_notif["note"]["title"] == "微信支付凭证"
    assert svc_notif["note"]["fields"] == [
        {"key": "付款金额", "value": "￥128.00"},
        {"key": "收款商户", "value": "星巴克咖啡"},
    ]

    mini_prog = parse_wcdb_message(
        {
            "local_id": 122,
            "server_id": "90122",
            "local_type": (33 << 32) | 49,
            "create_time": 1735020022,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>33</type><title>瑞幸咖啡点单</title><sourcedisplayname>瑞幸咖啡</sourcedisplayname>"
                "<weappinfo><appid>wx_luckin_01</appid><username>gh_luckin@app</username>"
                "<pagepath>pages/menu/index.html?shop=12</pagepath></weappinfo></appmsg></msg>"
            ),
        },
        "wxid_alice",
    )["data"]
    assert mini_prog["msg_type"] == "link"
    assert mini_prog["link"]["app_type"] == 33
    assert mini_prog["link"]["mini_program"] == {
        "app_id": "wx_luckin_01",
        "app_username": "gh_luckin@app",
        "page_path": "pages/menu/index.html?shop=12",
    }

    # 9. Recursive 49/57 <refermsg> quoting rich AppMsg (49/6 file) + <partialtext>
    quoted_file_xml = (
        "&lt;msg&gt;&lt;appmsg&gt;&lt;type&gt;6&lt;/type&gt;&lt;title&gt;系统架构图.pdf&lt;/title&gt;&lt;/appmsg&gt;&lt;/msg&gt;"
    )
    rich_quote = parse_wcdb_message(
        {
            "local_id": 123,
            "server_id": "90123",
            "local_type": (57 << 32) | 49,
            "create_time": 1735020023,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>57</type><title>第 3 页需要补充时序图</title>"
                f"<refermsg><type>49</type><svrid>90050</svrid><displayname>鲍勃</displayname>"
                f"<content>{quoted_file_xml}</content>"
                "<partialtext><text>核心链路</text></partialtext></refermsg></appmsg></msg>"
            ),
        },
        "wxid_alice",
    )["data"]
    assert rich_quote["quote"] == {
        "svr_id": "90050",
        "sender_name": "鲍勃",
        "type": "file",
        "text": "[文件] 系统架构图.pdf",
        "partial_text": "核心链路",
    }

    # 10. Nested multi-level 49/19 combined chat history (datatype="17" <recordxml>)
    leaf_record = (
        "&lt;recordinfo&gt;&lt;title&gt;子群聊天记录&lt;/title&gt;&lt;datalist&gt;"
        "&lt;dataitem datatype=&quot;1&quot;&gt;&lt;sourcename&gt;查理&lt;/sourcename&gt;"
        "&lt;sourcetime&gt;09:30&lt;/sourcetime&gt;&lt;datadesc&gt;底层日志已确认&lt;/datadesc&gt;&lt;/dataitem&gt;"
        "&lt;/datalist&gt;&lt;/recordinfo&gt;"
    )
    outer_record = (
        "&lt;recordinfo&gt;&lt;title&gt;外部转发记录&lt;/title&gt;&lt;datalist&gt;"
        "&lt;dataitem datatype=&quot;17&quot;&gt;&lt;sourcename&gt;鲍勃&lt;/sourcename&gt;"
        "&lt;sourcetime&gt;10:00&lt;/sourcetime&gt;&lt;datatitle&gt;子群聊天记录&lt;/datatitle&gt;"
        f"&lt;recordxml&gt;{leaf_record}&lt;/recordxml&gt;&lt;/dataitem&gt;"
        "&lt;/datalist&gt;&lt;/recordinfo&gt;"
    )
    nested_hist = parse_wcdb_message(
        {
            "local_id": 124,
            "server_id": "90124",
            "local_type": (19 << 32) | 49,
            "create_time": 1735020024,
            "is_sender": 0,
            "message_content": f"<msg><appmsg><type>19</type><title>外部转发记录</title><recorditem>{outer_record}</recorditem></appmsg></msg>",
        },
        "wxid_alice",
    )["data"]
    assert nested_hist["msg_type"] == "chat_history"
    top_item = nested_hist["chat_history"]["items"][0]
    assert top_item["type"] == "chat_history"
    assert top_item["nested_title"] == "子群聊天记录"
    assert top_item["nested_items"] == [
        {"sender": "查理", "time": "09:30", "type": "text", "content": "底层日志已确认"}
    ]

    # 11. 10002 <sysmsg type="sysmsgtemplate"> rendering vs internal control XML / cancelled voice suppression
    sys_tmpl = parse_wcdb_message(
        {
            "local_id": 125,
            "server_id": "90125",
            "local_type": 10002,
            "create_time": 1735020025,
            "is_sender": 0,
            "message_content": (
                '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template type="tmpl_type_profile">'
                "<template><![CDATA[\"$username$\"邀请\"$names$\"加入了群聊]]></template>"
                "<link_list>"
                '<link name="username" type="link_profile"><memberlist><member><username>wxid_alice</username><nickname>爱丽丝</nickname></member></memberlist></link>'
                '<link name="names" type="link_profile"><separator>、</separator><memberlist>'
                "<member><username>wxid_bob</username><nickname>鲍勃</nickname></member>"
                "<member><username>wxid_charlie</username><nickname>查理</nickname></member>"
                "</memberlist></link>"
                "</link_list></content_template></sysmsgtemplate></sysmsg>"
            ),
        },
        "123@chatroom",
    )["data"]
    assert sys_tmpl["msg_type"] == "system"
    assert sys_tmpl["text"] == '"爱丽丝"邀请"鲍勃、查理"加入了群聊'

    ctrl_ignored = parse_wcdb_message(
        {
            "local_id": 126,
            "server_id": "90126",
            "local_type": 10002,
            "create_time": 1735020026,
            "is_sender": 0,
            "message_content": '<sysmsg type="functionmsg"><functionmsg><cgi>/cgi-bin/micromsg-bin/addmsg</cgi></functionmsg></sysmsg>',
        },
        "123@chatroom",
    )
    assert ctrl_ignored["event_type"] == "message.ignored"

    cancelled_voice = parse_wcdb_message(
        {
            "local_id": 127,
            "server_id": "0",
            "local_type": 34,
            "create_time": 1735020027,
            "is_sender": 0,
            "message_content": '<msg><voicemsg voicelength="0" cancel="1" /></msg>',
        },
        "wxid_alice",
    )
    assert cancelled_voice["event_type"] == "message.ignored"


async def test_db_watcher_cross_dbs_emoticon_openim_and_tail_mutations(tmp_path: Path) -> None:
    account_root = tmp_path / "xwechat_files" / "wxid_me"
    db_storage = account_root / "db_storage"
    media_root = account_root / "msg"
    emoticon_files = account_root / "emoticon"
    for d in (
        db_storage / "message",
        db_storage / "contact",
        db_storage / "head_image",
        db_storage / "emoticon",
        media_root,
        emoticon_files,
    ):
        d.mkdir(parents=True, exist_ok=True)

    # 1. contact.db with extended columns + chat_room + chat_room_info_detail
    c_conn = sqlite3.connect(db_storage / "contact" / "contact.db")
    c_conn.executescript(
        """
        CREATE TABLE contact (
            username TEXT PRIMARY KEY,
            alias TEXT,
            remark TEXT,
            nick_name TEXT,
            small_head_url TEXT,
            big_head_url TEXT,
            signature TEXT,
            province TEXT,
            city TEXT,
            verify_flag INTEGER
        );
        CREATE TABLE chatroom_member (
            room_id TEXT,
            wxid TEXT,
            nickname TEXT,
            display_name TEXT
        );
        CREATE TABLE chat_room (
            username TEXT PRIMARY KEY,
            owner TEXT
        );
        CREATE TABLE chat_room_info_detail (
            room_username TEXT PRIMARY KEY,
            announcement TEXT
        );
        """
    )
    c_conn.execute(
        "INSERT INTO contact VALUES ('wxid_alice', 'alice_wx', '老备注', 'Alice', '', 'https://avatar/alice', '保持热爱', '浙江', '杭州', 0)"
    )
    c_conn.execute(
        "INSERT INTO contact VALUES ('888@chatroom', '', '核心架构群', 'Arch Group', '', '', '', '', '', 0)"
    )
    c_conn.execute("INSERT INTO chatroom_member VALUES ('888@chatroom', 'wxid_alice', 'Alice', '爱丽丝')")
    c_conn.execute("INSERT INTO chat_room VALUES ('888@chatroom', 'wxid_alice')")
    c_conn.execute("INSERT INTO chat_room_info_detail VALUES ('888@chatroom', '每周三晚八点技术分享')")
    c_conn.commit()
    c_conn.close()

    # 2. openim_contact.db (must NOT shadow contact.db, and must enrich WeCom company name)
    o_conn = sqlite3.connect(db_storage / "contact" / "openim_contact.db")
    o_conn.executescript(
        """
        CREATE TABLE openim_wording_info (
            wording_id TEXT PRIMARY KEY,
            wording TEXT
        );
        CREATE TABLE openim_contact (
            username TEXT PRIMARY KEY,
            nick_name TEXT,
            remark TEXT,
            big_head_url TEXT,
            desc_wording_id TEXT
        );
        """
    )
    o_conn.execute("INSERT INTO openim_wording_info VALUES ('w_001', '字节跳动')")
    o_conn.execute(
        "INSERT INTO openim_contact VALUES ('wm_zhang@openim', '张工', '字节张工', 'https://avatar/wecom', 'w_001')"
    )
    o_conn.commit()
    o_conn.close()

    # 3. head_image.db using legacy ContactHeadImg1 schema
    h_conn = sqlite3.connect(db_storage / "head_image" / "head_image.db")
    h_conn.execute("CREATE TABLE ContactHeadImg1 (usrName TEXT PRIMARY KEY, smallHeadBuf BLOB)")
    h_conn.execute(
        "INSERT INTO ContactHeadImg1 VALUES (?, ?)",
        ("wm_zhang@openim", b"\x89PNG\r\n\x1a\nAVATAR_PNG"),
    )
    h_conn.commit()
    h_conn.close()

    # 4. emoticon.db + sibling emoticon/<md5> plaintext WXGF file
    sticker_md5 = "f0e1d2c3b4a5968778695a4b3c2d1e0f"
    e_conn = sqlite3.connect(db_storage / "emoticon" / "emoticon.db")
    e_conn.execute("CREATE TABLE kCustomEmoticonTable (md5 TEXT PRIMARY KEY, cdn_url TEXT, thumb_url TEXT)")
    e_conn.execute(
        "INSERT INTO kCustomEmoticonTable VALUES (?, ?, ?)",
        (sticker_md5, "https://emoji.qpic.cn/cdn_wxgf_1", "https://emoji.qpic.cn/thumb_1"),
    )
    e_conn.commit()
    e_conn.close()
    (emoticon_files / sticker_md5).write_bytes(b"wxgf\x10\x00\x00\x00\x00\x00\x00\x01ftyphevc")

    # 5. message_0.db seeded with one historical row so flood guard finishes cleanly
    msg_db = db_storage / "message" / "message_0.db"
    t_alice = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"
    m_conn = sqlite3.connect(msg_db)
    m_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    m_conn.execute("INSERT INTO Name2Id VALUES ('wxid_alice')")
    m_conn.execute(
        f'CREATE TABLE "{t_alice}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, '
        "create_time INTEGER, is_sender INTEGER, message_content BLOB)"
    )
    m_conn.execute(f'INSERT INTO "{t_alice}" VALUES (1, "99001", 1, 1735000001, 0, "seed")')
    m_conn.commit()
    m_conn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "catb_events.db",
        media_root=media_root,
        poll_interval=0.05,
        media_wait_timeout=0.3,
        self_wxid="wxid_me",
    )
    try:
        assert await watcher.poll_once() == 0

        # A. Contact merge: contact.db + openim_contact.db + group owner/announcement + ContactHeadImg1 avatar
        contacts = {c["wxid"]: c for c in watcher.get_contacts()}
        assert "wxid_alice" in contacts
        assert contacts["wxid_alice"]["region"] == "浙江 杭州"
        assert contacts["wxid_alice"]["signature"] == "保持热爱"
        assert "wm_zhang@openim" in contacts
        assert contacts["wm_zhang@openim"]["is_wecom"] is True
        assert contacts["wm_zhang@openim"]["organization"] == "字节跳动"

        grp_info = watcher.get_group_members("888@chatroom")
        assert grp_info is not None
        assert grp_info["owner"] == "wxid_alice"
        assert grp_info["announcement"] == "每周三晚八点技术分享"

        av = watcher.get_avatar("wm_zhang@openim")
        assert av is not None and av[1] == "image/png"

        # B. Contact remark update emits `contact.updated` SSE event
        c_upd = sqlite3.connect(db_storage / "contact" / "contact.db")
        c_upd.execute("UPDATE contact SET remark = '新备注爱丽丝' WHERE username = 'wxid_alice'")
        c_upd.commit()
        c_upd.close()
        watcher._contacts_loaded_at = 0.0  # force immediate reload on next poll
        await watcher.poll_once()
        evs_after_contact = watcher.get_events_after(0)
        assert any(
            e["type"] == "contact.updated"
            and e["data"]["wxid"] == "wxid_alice"
            and e["data"]["remark"] == "新备注爱丽丝"
            for e in evs_after_contact
        )
        cursor_id = evs_after_contact[-1]["id"]

        # C. Sticker cross-DB `emoticon.db` CDN enrichment + sibling `emoticon/` WXGF magic MIME detection
        m2 = sqlite3.connect(msg_db)
        m2.execute(
            f'INSERT INTO "{t_alice}" VALUES (2, "99002", 47, 1735000010, 0, ?)',
            (f'<msg><emoji md5="{sticker_md5}" len="128" /></msg>',),
        )
        # Also insert a 49/74 upload-in-progress placeholder (local_id=3) -> MUST be suppressed!
        m2.execute(
            f'INSERT INTO "{t_alice}" VALUES (3, "0", ?, 1735000011, 1, ?)',
            (
                (74 << 32) | 49,
                "<msg><appmsg><type>74</type><title>spec_v2.pdf</title></appmsg></msg>",
            ),
        )
        # And a normal incoming text row (local_id=4, svr_id="99004") that will later be recalled in-place!
        m2.execute(
            f'INSERT INTO "{t_alice}" VALUES (4, "99004", 1, 1735000012, 0, "稍后会被原地撤回的消息")'
        )
        m2.commit()
        m2.close()

        await watcher.poll_once()
        batch1 = watcher.get_events_after(cursor_id)
        # Only local_id=2 (sticker) and local_id=4 (text) should be emitted; local_id=3 (49/74) is suppressed!
        assert [e["data"].get("local_id") for e in batch1] == [2, 4]
        st_ev = batch1[0]["data"]
        assert st_ev["msg_type"] == "sticker"
        assert st_ev["media"]["available"] is True
        assert st_ev["media"]["cdn_url"] == "https://emoji.qpic.cn/cdn_wxgf_1"
        assert st_ev["media"]["thumb_url"] == "https://emoji.qpic.cn/thumb_1"
        assert st_ev["media"]["mime"] == "image/wxgf"

        resolved_st = watcher.resolve_media("wxid_alice:2", tier="full")
        assert resolved_st is not None
        assert resolved_st["is_dat"] is False
        assert resolved_st["mime"] == "image/wxgf"
        cursor_id = batch1[-1]["id"]

        # D. Tail-window in-place mutation 1 (`49/74 -> 49/6` file upload completion)
        #    and mutation 2 (`local_type=1 -> 10000` in-place recall notice)
        (media_root / "spec_v2.pdf").write_bytes(b"%PDF-1.7\nfinished upload\n")
        m3 = sqlite3.connect(msg_db)
        m3.execute(
            f'UPDATE "{t_alice}" SET server_id = "99003", local_type = ?, message_content = ? WHERE local_id = 3',
            (
                (6 << 32) | 49,
                "<msg><appmsg><type>6</type><title>spec_v2.pdf</title>"
                "<appattach><totallen>24</totallen><fileext>pdf</fileext></appattach></appmsg></msg>",
            ),
        )
        m3.execute(
            f'UPDATE "{t_alice}" SET local_type = 10000, message_content = ? WHERE local_id = 4',
            ('"新备注爱丽丝" 撤回了一条消息',),
        )
        m3.commit()
        m3.close()

        await watcher.poll_once()
        batch2 = watcher.get_events_after(cursor_id)
        file_ev = next((e for e in batch2 if e["type"] == "message.created"), None)
        rev_ev = next((e for e in batch2 if e["type"] == "message.revoked"), None)
        assert file_ev is not None
        assert file_ev["data"]["local_id"] == 3
        assert file_ev["data"]["msg_type"] == "file"
        assert file_ev["data"]["media"]["filename"] == "spec_v2.pdf"
        assert file_ev["data"]["media"]["available"] is True

        assert rev_ev is not None
        assert rev_ev["data"]["local_id"] == 4
        assert rev_ev["data"]["svr_id"] == "99004"
        assert "撤回了一条消息" in rev_ev["data"]["replace_text"]
    finally:
        await watcher.stop()
        pool.close()


async def test_wait_for_outbound_messages_batch_and_partial(tmp_path: Path) -> None:
    import hashlib

    from wechat_box.db_watcher import DBWatcher
    from wechat_box.sqlcipher_pool import SQLCipherPool

    account_root = tmp_path / "xwechat_files" / "wxid_me"
    db_storage = account_root / "db_storage"
    (db_storage / "message").mkdir(parents=True, exist_ok=True)
    msg_db = db_storage / "message" / "message_0.db"
    t_alice = "Msg_" + hashlib.md5(b"wxid_alice").hexdigest()

    conn = sqlite3.connect(msg_db)
    conn.executescript(
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id VALUES (1, 'wxid_me'), (2, 'wxid_alice');
        CREATE TABLE "{t_alice}" (
            local_id INTEGER PRIMARY KEY,
            server_id TEXT,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT
        );
        INSERT INTO "{t_alice}" VALUES (1, '99001', 1, 1735000001, 0, 'init');
        """
    )
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=account_root, poll_interval=0.02, self_wxid="wxid_me")
    await watcher.start()
    try:
        async def _insert_rows() -> None:
            await asyncio.sleep(0.03)
            c = sqlite3.connect(msg_db)
            c.execute(f'INSERT INTO "{t_alice}" VALUES (2, "99101", 3, 1735000002, 1, "<msg/>")')
            c.execute(f'INSERT INTO "{t_alice}" VALUES (3, "99999", 1, 1735000003, 0, "inbound noise")')
            c.execute(f'INSERT INTO "{t_alice}" VALUES (4, "99102", 3, 1735000004, 1, "<msg/>")')
            c.execute(f'INSERT INTO "{t_alice}" VALUES (5, "99103", 43, 1735000005, 1, "<msg/>")')
            c.commit()
            c.close()

        writer = asyncio.create_task(_insert_rows())
        confirmed = await watcher.wait_for_outbound_messages("wxid_alice", after_local_id=1, expected_count=3, timeout=1.0)
        await writer
        assert [r["svr_id"] for r in confirmed] == ["99101", "99102", "99103"]
        assert [r["local_id"] for r in confirmed] == [2, 4, 5]

        # Partial confirmation: request 3 after local_id=5 when only 1 new outbound row arrives before timeout
        c2 = sqlite3.connect(msg_db)
        c2.execute(f'INSERT INTO "{t_alice}" VALUES (6, "99104", 3, 1735000006, 1, "<msg/>")')
        c2.commit()
        c2.close()
        partial = await watcher.wait_for_outbound_messages("wxid_alice", after_local_id=5, expected_count=3, timeout=0.06)
        assert [r["svr_id"] for r in partial] == ["99104"]
    finally:
        await watcher.stop()
        pool.close()


def _encode_pb_varint(val: int) -> bytes:
    out = bytearray()
    v = int(val)
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _encode_pb_bytes(field_num: int, payload: bytes) -> bytes:
    return _encode_pb_varint((field_num << 3) | 2) + _encode_pb_varint(len(payload)) + payload


def _encode_pb_uint(field_num: int, val: int) -> bytes:
    return _encode_pb_varint((field_num << 3) | 0) + _encode_pb_varint(val)


def _make_packed_transcript(status: int, text: str = "") -> bytes:
    inner = _encode_pb_uint(1, status)
    if text:
        inner += _encode_pb_bytes(2, text.encode("utf-8"))
    # Include an unrelated field 1 path hint so we prove coexistence with other packed_info_data fields
    return _encode_pb_bytes(1, b"voice/msg_01.aud") + _encode_pb_bytes(5, inner)


async def test_extract_voice_transcript_and_db_watcher_wait_for_voice_transcript(tmp_path: Path) -> None:
    import hashlib

    import zstandard as zstd

    from wechat_box.db_watcher import DBWatcher
    from wechat_box.parser import extract_voice_transcript, parse_wcdb_message
    from wechat_box.sqlcipher_pool import SQLCipherPool

    # 1. Pure wire-format Field 5 decoding (raw, Zstd-compressed, failed=3, and split repeated Field 5 chunks)
    raw_done = _make_packed_transcript(2, "你好，明天上午十点开会。")
    assert extract_voice_transcript(raw_done) == {"status": "done", "text": "你好，明天上午十点开会。"}
    zstd_done = zstd.ZstdCompressor().compress(raw_done)
    assert extract_voice_transcript(zstd_done) == {"status": "done", "text": "你好，明天上午十点开会。"}

    raw_failed = _make_packed_transcript(3, "")
    assert extract_voice_transcript(raw_failed) == {"status": "failed", "text": ""}

    split_f5 = _encode_pb_bytes(5, _encode_pb_uint(1, 2)) + _encode_pb_bytes(5, _encode_pb_bytes(2, "分段合并测试".encode()))
    assert extract_voice_transcript(split_f5) == {"status": "done", "text": "分段合并测试"}

    parsed_voice = parse_wcdb_message(
        {
            "local_id": 10,
            "server_id": "90010",
            "local_type": 34,
            "create_time": 1735000010,
            "is_sender": 0,
            "message_content": '<msg><voicemsg voicelength="5800" length="4200" /></msg>',
            "packed_info_data": zstd_done,
        },
        "wxid_alice",
    )["data"]
    assert parsed_voice["msg_type"] == "voice"
    assert parsed_voice["transcript"] == {"status": "done", "text": "你好，明天上午十点开会。"}

    # 2. DBWatcher.inspect_voice_message & wait_for_voice_transcript
    account_root = tmp_path / "xwechat_files" / "wxid_me"
    db_storage = account_root / "db_storage"
    (db_storage / "message").mkdir(parents=True, exist_ok=True)
    msg_db = db_storage / "message" / "message_0.db"
    t_alice = "Msg_" + hashlib.md5(b"wxid_alice").hexdigest()

    conn = sqlite3.connect(msg_db)
    conn.executescript(
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id VALUES (1, 'wxid_me'), (2, 'wxid_alice');
        CREATE TABLE "{t_alice}" (
            local_id INTEGER PRIMARY KEY,
            server_id TEXT,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT,
            packed_info_data BLOB
        );
        """
    )
    conn.executemany(
        f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, ?, ?, ?)',
        [
            (1, "91001", 1, 1735000001, 0, "普通文本", None),
            (2, "91002", 34, 1735000002, 0, '<msg><voicemsg voicelength="6100" length="3000" /></msg>', None),
            (3, "91003", 1, 1735000003, 0, "左侧后续消息", None),
            (4, "91004", 1, 1735000004, 1, "右侧自发1", None),
            (5, "91005", 10000, 1735000005, 0, "系统提示不计气泡偏移", None),
            (6, "91006", 1, 1735000006, 1, "右侧自发2", None),
            (7, "91007", 34, 1735000007, 0, '<msg><voicemsg voicelength="2000" length="1200" /></msg>', None),
        ],
    )
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=account_root, poll_interval=0.02, self_wxid="wxid_me")
    await watcher.start()
    try:
        non_voice = watcher.inspect_voice_message("wxid_alice", msg_uid="wxid_alice:1")
        assert non_voice is not None and non_voice["is_voice"] is False

        v_meta = watcher.inspect_voice_message("wxid_alice", msg_uid="wxid_alice:2")
        assert v_meta is not None
        assert v_meta["is_voice"] is True
        assert v_meta["is_outbound"] is False
        # Newer rows after local_id=2: left=[3, 7] (2 rows), right=[4, 6] (2 rows), system=[5] (ignored)
        assert v_meta["side_offset"] == 2
        assert v_meta["total_offset"] == 4
        assert v_meta["duration_sec"] == 6

        async def _simulate_wechat_cgi_write() -> None:
            await asyncio.sleep(0.03)
            c = sqlite3.connect(msg_db)
            # First write status=1 (in-progress) -> watcher must keep waiting!
            c.execute(f'UPDATE "{t_alice}" SET packed_info_data = ? WHERE local_id = 2', (_make_packed_transcript(1, ""),))
            c.commit()
            c.close()
            await asyncio.sleep(0.04)
            c = sqlite3.connect(msg_db)
            c.execute(
                f'UPDATE "{t_alice}" SET packed_info_data = ? WHERE local_id = 2',
                (_make_packed_transcript(2, "异步落库转写成功"),),
            )
            c.execute(
                f'UPDATE "{t_alice}" SET packed_info_data = ? WHERE local_id = 7',
                (_make_packed_transcript(3, ""),),
            )
            c.commit()
            c.close()

        writer = asyncio.create_task(_simulate_wechat_cgi_write())
        got_done = await watcher.wait_for_voice_transcript("wxid_alice", 2, timeout=1.5)
        got_fail = await watcher.wait_for_voice_transcript("wxid_alice", 7, timeout=1.5)
        await writer

        assert got_done == {"status": "done", "text": "异步落库转写成功"}
        assert got_fail == {"status": "failed", "text": ""}
    finally:
        await watcher.stop()
        pool.close()


async def test_db_watcher_get_message_item_by_uid_and_svr_id(tmp_path: Path) -> None:
    import hashlib

    from wechat_box.db_watcher import DBWatcher
    from wechat_box.sqlcipher_pool import SQLCipherPool

    account_root = tmp_path / "xwechat_files" / "wxid_me"
    db_storage = account_root / "db_storage"
    (db_storage / "message").mkdir(parents=True, exist_ok=True)
    (db_storage / "contact").mkdir(parents=True, exist_ok=True)
    msg_db = db_storage / "message" / "message_0.db"
    contact_db = db_storage / "contact" / "contact.db"

    cconn = sqlite3.connect(contact_db)
    cconn.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, remark TEXT, nick_name TEXT, small_head_url TEXT, big_head_url TEXT)"
    )
    cconn.execute("INSERT INTO contact VALUES ('wxid_bob', 'bob_id', '老鲍', 'Bob', '', '')")
    cconn.commit()
    cconn.close()

    t_room = "Msg_" + hashlib.md5(b"555@chatroom").hexdigest()
    mconn = sqlite3.connect(msg_db)
    mconn.executescript(
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id VALUES (1, 'wxid_me'), (2, '555@chatroom'), (3, 'wxid_bob');
        CREATE TABLE "{t_room}" (
            local_id INTEGER PRIMARY KEY,
            server_id TEXT,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT,
            packed_info_data BLOB
        );
        """
    )
    link_xml = (
        "wxid_bob:\n<msg><appmsg><title>零注入架构解析</title>"
        "<des>详细技术拆解</des><type>5</type>"
        "<url>https://mp.weixin.qq.com/s/zero_inject</url></appmsg></msg>"
    )
    file_xml = (
        "wxid_bob:\n<msg><appmsg><title>报价单2026.xlsx</title><type>6</type>"
        "<appattach><totallen>128</totallen><fileext>xlsx</fileext></appattach></appmsg></msg>"
    )
    (account_root / "报价单2026.xlsx").write_bytes(b"PK\x03\x04fake-xlsx-bytes")

    mconn.executemany(
        f'INSERT INTO "{t_room}" VALUES (?, ?, ?, ?, ?, ?, ?)',
        [
            (10, "95010", 49, 1735010010, 0, link_xml, None),
            (11, "95011", (6 << 32) | 49, 1735010020, 0, file_xml, _encode_pb_bytes(1, "报价单2026.xlsx".encode())),
        ],
    )
    mconn.commit()
    mconn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=account_root, self_wxid="wxid_me")
    try:
        watcher.get_contacts()
        item_link = watcher.get_message_item("555@chatroom", msg_uid="555@chatroom:10")
        assert item_link is not None
        assert item_link["msg_type"] == "link"
        assert item_link["sender_name"] == "老鲍"
        assert item_link["link"]["url"] == "https://mp.weixin.qq.com/s/zero_inject"

        item_file = watcher.get_message_item("555@chatroom", svr_id="95011")
        assert item_file is not None
        assert item_file["msg_type"] == "file"
        assert item_file["media"]["available"] is True
        assert item_file["media"]["filename"] == "报价单2026.xlsx"
        # Media index must also be recorded so `/v1/media/555@chatroom:11` resolves historical rows!
        resolved = watcher.resolve_media("555@chatroom:11", tier="full")
        assert resolved is not None and resolved["filename"] == "报价单2026.xlsx"

        assert watcher.get_message_item("555@chatroom", msg_uid="555@chatroom:999") is None
    finally:
        await watcher.stop()
        pool.close()


@pytest.mark.asyncio
async def test_chat_history_rich_metadata_and_rec_submedia_resolution(tmp_path: Path) -> None:
    import html

    account_root = tmp_path / "wxid_me_1234"
    db_storage = account_root / "db_storage"
    (db_storage / "message").mkdir(parents=True, exist_ok=True)
    msg_db = db_storage / "message" / "message_0.db"

    room_id = "555@chatroom"
    room_md5 = hashlib.md5(room_id.encode("utf-8")).hexdigest()
    t_room = f"Msg_{room_md5}"

    nested_inner = html.escape(
        '<recordinfo><title>财务子记录</title><datalist>'
        '<dataitem datatype="8" dataid="doc_nested_1">'
        '<sourcename>Carol</sourcename><sourcetime>2026-12-28 09:05</sourcetime>'
        '<srcMsgCreateTime>1766883900</srcMsgCreateTime>'
        '<datatitle>季度财报.pdf</datatitle><datafmt>pdf</datafmt><datasize>24</datasize>'
        '<datasrcpath>../../../../etc/passwd</datasrcpath>'
        "</dataitem>"
        "</datalist></recordinfo>"
    )
    card_xml_escaped = html.escape('<msg username="wxid_card99" nickname="架构师阿凯" alias="kai_arch" />')
    outer_record = html.escape(
        "<recordinfo><title>项目群的聊天记录</title><datalist>"
        '<dataitem datatype="2" dataid="img001">'
        "<sourcename>Bob</sourcename><sourcetime>2026-12-27 23:45</sourcetime>"
        "<srcMsgCreateTime>1766850300</srcMsgCreateTime>"
        "<sourceheadurl>https://wx.qlogo.cn/mmhead/bob_132</sourceheadurl>"
        "<dataitemsource><fromusr>wxid_bob</fromusr></dataitemsource>"
        "<fullmd5>aabbccddeeff00112233445566778899</fullmd5>"
        "<thumbfullmd5>11223344556677889900aabbccddeeff</thumbfullmd5>"
        "<datasize>128</datasize>"
        "</dataitem>"
        '<dataitem datatype="16" dataid="card002">'
        "<sourcename>Bob</sourcename><sourcetime>2026-12-27 23:46</sourcetime>"
        f"<datadesc>{card_xml_escaped}</datadesc>"
        "</dataitem>"
        f'<dataitem datatype="17" dataid="rec003"><sourcename>Alice</sourcename>'
        f"<sourcetime>2026-12-28 09:10</sourcetime><datatitle>财务子记录</datatitle>"
        f"<recordxml>{nested_inner}</recordxml></dataitem>"
        "</datalist></recordinfo>"
    )
    msg_xml = (
        f"wxid_bob:\n<msg><appmsg><title>项目群的聊天记录</title><type>19</type>"
        f"<recorditem>{outer_record}</recorditem></appmsg></msg>"
    )

    mconn = sqlite3.connect(msg_db)
    mconn.executescript(
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id VALUES (1, 'wxid_me'), (2, '{room_id}'), (3, 'wxid_bob');
        CREATE TABLE "{t_room}" (
            local_id INTEGER PRIMARY KEY,
            server_id TEXT,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT,
            packed_info_data BLOB
        );
        """
    )
    mconn.execute(
        f'INSERT INTO "{t_room}" VALUES (?, ?, ?, ?, ?, ?, ?)',
        (20, "96020", (19 << 32) | 49, 1766884200, 0, msg_xml, None),
    )
    mconn.commit()
    mconn.close()

    # Write simulated WeChat 4.x Rec attachments on disk (including an outside file to verify traversal block)
    outside_secret = tmp_path / "passwd"
    outside_secret.write_bytes(b"root:x:0:0")
    rec_dir = account_root / "msg" / "attach" / room_md5 / "2026-12" / "Rec" / "20"
    (rec_dir / "F" / "doc_nested_1").mkdir(parents=True, exist_ok=True)
    xor_key = 0x5A
    png_raw = b"\x89PNG\r\n\x1a\nfull-image-payload"
    jpg_thumb = b"\xff\xd8\xff\xe0thumb-jpeg"
    (rec_dir / "img001.dat").write_bytes(bytes(b ^ xor_key for b in png_raw))
    (rec_dir / "img001_t.dat").write_bytes(bytes(b ^ xor_key for b in jpg_thumb))
    (rec_dir / "F" / "doc_nested_1" / "季度财报.pdf").write_bytes(b"%PDF-1.7-quarterly-report")

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=account_root / "msg",
        self_wxid="wxid_me",
        dat_xor_key=xor_key,
    )
    try:
        msg_item = watcher.get_message_item(room_id, msg_uid=f"{room_id}:20")
        assert msg_item is not None
        items = msg_item["chat_history"]["items"]
        assert len(items) == 3

        img_it = items[0]
        assert img_it["data_id"] == "img001"
        assert img_it["sender_id"] == "wxid_bob"
        assert img_it["timestamp"] == 1766850300
        assert img_it["avatar_url"] == "https://wx.qlogo.cn/mmhead/bob_132"
        assert img_it["md5"] == "aabbccddeeff00112233445566778899"
        assert img_it["thumb_md5"] == "11223344556677889900aabbccddeeff"

        card_it = items[1]
        assert card_it["type"] == "card"
        assert "<msg" not in card_it["content"]
        assert "架构师阿凯" in card_it["content"]

        nested_file_it = items[2]["nested_items"][0]
        assert nested_file_it["data_id"] == "doc_nested_1"
        assert nested_file_it["title"] == "季度财报.pdf"
        assert nested_file_it["ext"] == "pdf"
        assert nested_file_it["timestamp"] == 1766883900

        # Resolve Rec sub-media (thumbnail, full .dat, and nested 2_0 file; block ../ traversal)
        res_thumb = watcher.resolve_history_item_media(f"{room_id}:20", "0", tier="thumb")
        assert res_thumb is not None
        assert Path(res_thumb["path"]).name == "img001_t.dat"
        assert res_thumb["is_dat"] is True

        res_full = watcher.resolve_history_item_media(f"{room_id}:20", "0", tier="full")
        assert res_full is not None
        assert Path(res_full["path"]).name == "img001.dat"
        assert res_full["is_dat"] is True

        res_pdf = watcher.resolve_history_item_media(f"{room_id}:20", "2_0", tier="full")
        assert res_pdf is not None
        assert Path(res_pdf["path"]).resolve() != outside_secret.resolve()
        assert Path(res_pdf["path"]).name == "季度财报.pdf"
        assert res_pdf["filename"] == "季度财报.pdf"

        assert watcher.resolve_history_item_media(f"{room_id}:20", "1", tier="full") is None
        assert watcher.resolve_history_item_media(f"{room_id}:20", "99", tier="full") is None
    finally:
        await watcher.stop()
        pool.close()


# ---------------------------------------------------------------------------
# 6. Linux WeChat 4.1.13.29 (arm64) Compatibility Regressions (Issue #2)
# ---------------------------------------------------------------------------


def test_key_extractor_tier3_masked_codec_ctx_simulated_proc_mem(tmp_path: Path) -> None:
    """Issue #2-1: 4.1.13.29 codec_ctx -> read_ctx -> 32B cyclic XOR masked keyspec & key fallback."""
    db_storage = tmp_path / "db_storage"
    (db_storage / "contact").mkdir(parents=True)
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "session").mkdir(parents=True)

    plain_template = _build_sqlite_with_reserve80(
        tmp_path,
        "tmpl_t3.db",
        lambda c: c.execute("CREATE TABLE kv(k TEXT, v TEXT)"),
    )

    salt1 = bytes.fromhex("a1a2a3a4a5a6a7a8a9aaabacadaeafb0")
    key1 = bytes.fromhex("11223344556677889900aabbccddeeff102030405060708090a0b0c0d0e0f001")
    (db_storage / "contact" / "contact.db").write_bytes(_encrypt_sqlcipher4_db(plain_template, key1, salt1))

    salt2 = bytes.fromhex("b1b2b3b4b5b6b7b8b9babbbcbdbebfc0")
    key2 = bytes.fromhex("ffeeddccbbaa998877665544332211000102030405060708090a0b0c0d0e0f10")
    (db_storage / "message" / "message_0.db").write_bytes(_encrypt_sqlcipher4_db(plain_template, key2, salt2))

    # DB 3 has NULL keyspec pointer in read_ctx, only read_ctx->key masked by the same process-wide 32B mask
    salt3 = bytes.fromhex("c1c2c3c4c5c6c7c8c9cacbcccdcecfd0")
    key3 = bytes.fromhex("5566778899aabbccddeeff0011223344abcdef0123456789fedcba9876543210")
    (db_storage / "session" / "session.db").write_bytes(_encrypt_sqlcipher4_db(plain_template, key3, salt3))

    mask = bytes.fromhex("3c7e91a45b2f8810d24e67c903fa15be84216d9f4a0c35e772b819d460e351ac")

    def _mask_buf(raw: bytes) -> bytes:
        return bytes(b ^ mask[i % 32] for i, b in enumerate(raw))

    proc_root = tmp_path / "proc"
    pid_dir = proc_root / "4243"
    pid_dir.mkdir(parents=True)

    # Region 1: 0x00010000 - 0x00020000 (heap holding salts, codec_ctx, read_ctx)
    # Region 2: 0x00030000 - 0x00040000 (anon arena holding key & keyspec buffers)
    mem_buf = bytearray(0x00040000)

    def _install_codec_ctx(
        slot: int,
        salt: bytes,
        raw_key: bytes,
        *,
        include_keyspec: bool = True,
    ) -> None:
        salt_addr = 0x10100 + slot * 0x100
        hmac_salt_addr = 0x10140 + slot * 0x100
        codec_ctx_addr = 0x12000 + slot * 0x100
        read_ctx_addr = 0x14000 + slot * 0x100
        key_buf_addr = 0x30100 + slot * 0x200
        hmac_key_buf_addr = 0x30140 + slot * 0x200
        keyspec_buf_addr = 0x30180 + slot * 0x200

        hmac_salt = bytes(b ^ 0x3A for b in salt)
        mem_buf[salt_addr : salt_addr + 16] = salt
        mem_buf[hmac_salt_addr : hmac_salt_addr + 16] = hmac_salt

        # codec_ctx: +0=kdf_salt*, +8=hmac_kdf_salt*, +32=read_ctx*, +40=write_ctx*
        struct.pack_into("<QQ", mem_buf, codec_ctx_addr, salt_addr, hmac_salt_addr)
        struct.pack_into("<QQ", mem_buf, codec_ctx_addr + 32, read_ctx_addr, read_ctx_addr)

        # read_ctx: +8=key*, +16=hmac_key*, +32=keyspec*
        struct.pack_into("<Q", mem_buf, read_ctx_addr + 8, key_buf_addr)
        struct.pack_into("<Q", mem_buf, read_ctx_addr + 16, hmac_key_buf_addr)
        struct.pack_into("<Q", mem_buf, read_ctx_addr + 32, keyspec_buf_addr if include_keyspec else 0)

        mem_buf[key_buf_addr : key_buf_addr + 32] = _mask_buf(raw_key)
        mem_buf[hmac_key_buf_addr : hmac_key_buf_addr + 32] = _mask_buf(b"\x5a" * 32)
        if include_keyspec:
            keyspec_plain = f"x'{raw_key.hex()}{salt.hex()}'".encode("ascii")
            assert len(keyspec_plain) == 99
            mem_buf[keyspec_buf_addr : keyspec_buf_addr + 99] = _mask_buf(keyspec_plain)

    # Install DB 3 (no keyspec) FIRST so fallback must wait for or reuse mask from DB 1/2
    _install_codec_ctx(0, salt3, key3, include_keyspec=False)
    _install_codec_ctx(1, salt1, key1, include_keyspec=True)
    _install_codec_ctx(2, salt2, key2, include_keyspec=True)

    (pid_dir / "mem").write_bytes(bytes(mem_buf))
    (pid_dir / "maps").write_text(
        "\n".join(
            [
                "00010000-00020000 rw-p 00000000 00:00 0 [heap]",
                "00030000-00040000 rw-p 00000000 00:00 0 ",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cache_path = tmp_path / "cache" / "db_keys.json"
    extractor = KeyExtractor(db_storage, cache_path, proc_root=proc_root)
    recovered = extractor.extract_for_pid(4243)

    assert recovered == {
        "contact/contact.db": key1.hex(),
        "message/message_0.db": key2.hex(),
        "session/session.db": key3.hex(),
    }
    assert extractor.load_cached_keys() == recovered


async def test_packed_info_nested_field4_local_stem_and_locate_media_no_md5_short_circuit(
    tmp_path: Path,
) -> None:
    """Issue #2-2: nested protobuf field 4 (0x22 0x20 <32hex>) & non-short-circuiting MD5 lookup."""
    local_stem = "e4d909c290d0fb1ca068ffaddf22cbd0"
    xml_md5 = "0123456789abcdef0123456789abcdef"

    # Inner protobuf: field 4 (tag 0x22 = '"'), length 32 (0x20 = ' '), followed by 32-char hex stem
    inner_pb = _pb_bytes(4, local_stem.encode("ascii"))
    assert inner_pb[:2] == b'" '
    packed_info = _pb_bytes(1, inner_pb)

    hints = extract_media_hints_from_packed_info(packed_info)
    assert hints["md5"] == local_stem
    assert local_stem in hints["md5s"]
    assert local_stem in hints["strings"]

    # Guard: a plain 50-byte string starting with "20..." must NOT be corrupted by protobuf recursion
    date_str = "2026-12-29/FileStorage/Image/abcdef123456789012345"
    assert len(date_str) == 50
    date_pb = _pb_bytes(1, date_str.encode("utf-8"))
    assert date_str in extract_protobuf_strings(date_pb)

    # DBWatcher._locate_media_files must search BOTH xml_md5 and packed_info local_stem (no `or` short-circuit)
    account_root = tmp_path / "wxid_demo"
    db_storage = account_root / "db_storage"
    db_storage.mkdir(parents=True)
    img_dir = account_root / "msg" / "attach" / "deadbeefdeadbeefdeadbeefdeadbeef" / "2026-12" / "Img"
    img_dir.mkdir(parents=True)
    thumb_file = img_dir / f"{local_stem}_t.dat"
    thumb_file.write_bytes(b"\x07\x08V2\x08\x07" + b"\x00" * 40)

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=account_root)
    try:
        msg_data = {
            "msg_uid": "wxid_alice:10",
            "thread_id": "wxid_alice",
            "local_id": 10,
            "svr_id": "999111222",
            "msg_type": "image",
            "media": {"md5": xml_md5, "filename": f"{xml_md5}.jpg", "mime": "image/jpeg"},
        }
        full_p, thumb_p = watcher._locate_media_files(msg_data, hints)
        assert full_p is None
        assert thumb_p == thumb_file

        # Once full image .dat lands under local_stem, both full and thumb are located
        full_file = img_dir / f"{local_stem}.dat"
        full_file.write_bytes(b"\x07\x08V2\x08\x07" + b"\x11" * 80)
        full_p2, thumb_p2 = watcher._locate_media_files(msg_data, hints)
        assert full_p2 == full_file
        assert thumb_p2 == thumb_file
    finally:
        await watcher.stop()
        pool.close()


def test_v4_v2_dat_aes_key_auto_extraction_cache_and_decrypt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #2-3: read-only extraction, caching, and decryption of V4 V2 .dat 16B AES-128-ECB key."""
    monkeypatch.delenv("WECHAT_DAT_AES_KEY", raising=False)

    account_root = tmp_path / "wxid_v2"
    db_storage = account_root / "db_storage"
    db_storage.mkdir(parents=True)
    img_dir = account_root / "msg" / "attach" / "11112222333344445555666677778888" / "2026-12" / "Img"
    img_dir.mkdir(parents=True)

    # WeChat 4.x V4 V2 key: first 16 ASCII bytes of a 32-char lowercase hex string in process memory
    full_hex_in_mem = b"a1b2c3d4e5f607189988776655443322"
    aes_key_16b = full_hex_in_mem[:16]

    def _build_v4_v2_dat(plain_head: bytes, middle: bytes, tail: bytes, xor_b: int) -> bytes:
        pad_len = (16 - (len(plain_head) % 16)) % 16
        aes_in = plain_head + (bytes([pad_len] * pad_len) if pad_len else b"")
        enc = Cipher(algorithms.AES(aes_key_16b), modes.ECB()).encryptor()
        aes_ct = enc.update(aes_in) + enc.finalize()
        tail_ct = bytes(b ^ xor_b for b in tail)
        return (
            V4_MAGIC_V2
            + struct.pack("<II", len(plain_head), len(tail))
            + b"\x00"
            + aes_ct
            + middle
            + tail_ct
        )

    jpg_head = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01" + b"\x42" * 48
    jpg_mid = b"JPEG_MIDDLE_BYTES" * 4
    jpg_tail = b"\x01\x02\x03\x04\xff\xd9"
    jpg_dat = img_dir / "sample1_t.dat"
    jpg_dat.write_bytes(_build_v4_v2_dat(jpg_head, jpg_mid, jpg_tail, 0x5E))

    png_head = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x33" * 21  # non-16-aligned (37B -> padded to 48B)
    png_mid = b"PNG_MIDDLE_BYTES" * 3
    png_tail = b"TAIL" + b"IEND\xaeB`\x82"
    png_dat = img_dir / "sample2.dat"
    png_dat.write_bytes(_build_v4_v2_dat(png_head, png_mid, png_tail, 0x2A))

    # Build simulated /proc/4244/mem containing decoys + the real 32-char hex key
    proc_root = tmp_path / "proc"
    pid_dir = proc_root / "4244"
    pid_dir.mkdir(parents=True)
    mem_buf = bytearray(0x8000)
    mem_buf[0x100:0x120] = b"deadbeef00112233445566778899aabb"  # decoy 1
    mem_buf[0x400:0x420] = b"00000000000000000000000000000000"  # decoy 2
    mem_buf[0x1200:0x1220] = full_hex_in_mem
    (pid_dir / "mem").write_bytes(bytes(mem_buf))
    (pid_dir / "maps").write_text("00000000-00008000 rw-p 00000000 00:00 0 [heap]\n", encoding="utf-8")

    cache_path = tmp_path / "cache" / "db_keys.json"
    extractor = KeyExtractor(db_storage, cache_path, proc_root=proc_root)
    recovered_key = extractor.extract_dat_aes_key_for_pid(4244)
    assert recovered_key == aes_key_16b
    assert not cache_path.exists()  # must not pollute db_keys.json
    assert extractor.load_cached_dat_aes_key() == aes_key_16b

    # Decrypt both V2 .dat files with the recovered key
    dec_jpg, mime_jpg = decrypt_dat_file(jpg_dat, aes_key=recovered_key)
    assert dec_jpg == jpg_head + jpg_mid + jpg_tail
    assert mime_jpg == "image/jpeg"

    dec_png, mime_png = decrypt_dat_file(png_dat, aes_key=recovered_key)
    assert dec_png == png_head + png_mid + png_tail
    assert mime_png == "image/png"

    # Cached key must satisfy subsequent calls without needing /proc/<pid>/mem
    (pid_dir / "mem").unlink()
    assert extractor.extract_dat_aes_key_for_pid(4244) == aes_key_16b






