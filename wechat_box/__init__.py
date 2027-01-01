"""Zero-injection WeChat 4.x read-side data layer and container daemon package."""

from __future__ import annotations

__version__ = "1.1.2"

__all__ = [
    "__version__",
    "KeyExtractor",
    "SQLCipherPool",
    "DBWatcher",
    "verify_sqlcipher4_page1",
    "decompress_wcdb_field",
    "decrypt_sqlcipher4_db_bytes",
    "decrypt_sqlcipher4_db_file",
    "decrypt_dat_bytes",
    "decrypt_dat_file",
    "stream_decrypted_dat",
    "parse_protobuf_fields",
    "parse_wcdb_message",
]

from wechat_box.dat_decrypt import (
    decrypt_dat_bytes,
    decrypt_dat_file,
    stream_decrypted_dat,
)
from wechat_box.db_watcher import DBWatcher
from wechat_box.key_extractor import KeyExtractor, verify_sqlcipher4_page1
from wechat_box.parser import parse_protobuf_fields, parse_wcdb_message
from wechat_box.sqlcipher_pool import (
    SQLCipherPool,
    decompress_wcdb_field,
    decrypt_sqlcipher4_db_bytes,
    decrypt_sqlcipher4_db_file,
)
