"""SQLite state store — 100% schema-compatible with legacy wechat-telegram-bridge `bridge.db`.

Preserves all legacy tables (`kv`, `threads`, `topics`, `msgmap`, `sent`, `articles`,
`article_cache`, `chat_histories`, `red_packets`, `tg_fwd_index`, `moment_notices`,
`tg_outbox`, `sticker_packs`, `sticker_pack_items`) without dropping any table or column.

Migration safeguard:
The `wechatd` integer SSE cursor is stored under `kv` key `"wechatd_cursor"`, NEVER under
legacy `"cursor"`, so migrating an existing `bridge.db` starts cleanly from cursor 0 without
colliding with an old `agent-wechat` cursor value.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

SENT_MAX_ROWS = 5_000
MSGMAP_MAX_ROWS = 100_000
ARTICLES_MAX_ROWS = 20_000
HISTORIES_MAX_ROWS = 20_000
RED_PACKETS_MAX_ROWS = 5_000
MOMENT_NOTICES_MAX_ROWS = 2_000
EPHEMERAL_KV_MAX_ROWS = 500
EPHEMERAL_KV_TTL_SEC = 7 * 24 * 3600
PRUNE_EVERY_WRITES = 200

WECHATD_CURSOR_KEY = "wechatd_cursor"

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS threads (
    wx_thread    TEXT PRIMARY KEY,
    tg_chat      INTEGER NOT NULL UNIQUE,
    title        TEXT,
    created_at   INTEGER NOT NULL,
    title_custom INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS topics (
    wx_thread    TEXT PRIMARY KEY,
    tg_chat      INTEGER NOT NULL,
    tg_topic     INTEGER NOT NULL,
    title        TEXT,
    created_at   INTEGER NOT NULL,
    title_custom INTEGER NOT NULL DEFAULT 0,
    UNIQUE (tg_chat, tg_topic)
);
CREATE TABLE IF NOT EXISTS msgmap (
    tg_chat   INTEGER NOT NULL,
    side      TEXT NOT NULL,
    tg_msg    INTEGER NOT NULL,
    wx_thread TEXT NOT NULL,
    wx_msg    TEXT,
    wx_server TEXT,
    PRIMARY KEY (tg_chat, side, tg_msg)
);
CREATE TABLE IF NOT EXISTS sent (
    wx_thread TEXT NOT NULL,
    wx_server TEXT NOT NULL,
    PRIMARY KEY (wx_thread, wx_server)
);
CREATE TABLE IF NOT EXISTS articles (
    id         TEXT PRIMARY KEY,
    url        TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS article_cache (
    url         TEXT PRIMARY KEY,
    final_url   TEXT NOT NULL,
    title       TEXT NOT NULL,
    account     TEXT NOT NULL DEFAULT '',
    author      TEXT NOT NULL DEFAULT '',
    published   INTEGER NOT NULL DEFAULT 0,
    cover       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL DEFAULT '',
    fetched_at  INTEGER NOT NULL,
    accessed_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS article_cache_accessed ON article_cache (accessed_at);
CREATE TABLE IF NOT EXISTS chat_histories (
    id          TEXT PRIMARY KEY,
    wx_msg      TEXT NOT NULL UNIQUE,
    wx_thread   TEXT NOT NULL,
    wx_server   TEXT NOT NULL DEFAULT '',
    source_json TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_histories_server ON chat_histories (wx_thread, wx_server);
CREATE TABLE IF NOT EXISTS red_packets (
    id              TEXT PRIMARY KEY,
    wx_msg          TEXT NOT NULL UNIQUE,
    wx_thread       TEXT NOT NULL,
    wx_server       TEXT NOT NULL DEFAULT '',
    claimed_cents   INTEGER NOT NULL DEFAULT 0,
    inline_msg_json TEXT NOT NULL DEFAULT '',
    created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS red_packets_server ON red_packets (wx_thread, wx_server);
CREATE INDEX IF NOT EXISTS msgmap_wx_msg ON msgmap (wx_msg);
CREATE INDEX IF NOT EXISTS msgmap_wx_server ON msgmap (wx_thread, wx_server);
CREATE INDEX IF NOT EXISTS msgmap_chat_thread ON msgmap (tg_chat, wx_thread, tg_msg);
CREATE INDEX IF NOT EXISTS msgmap_side_tg_msg ON msgmap (side, tg_msg);
CREATE TABLE IF NOT EXISTS tg_fwd_index (
    tg_chat     INTEGER NOT NULL,
    side        TEXT NOT NULL,
    tg_msg      INTEGER NOT NULL,
    tg_date     INTEGER NOT NULL,
    sender_kind TEXT NOT NULL,
    media_uid   TEXT NOT NULL DEFAULT '',
    text_hash   TEXT NOT NULL DEFAULT '',
    wx_thread   TEXT NOT NULL,
    wx_msg      TEXT,
    wx_server   TEXT,
    PRIMARY KEY (tg_chat, side, tg_msg)
);
CREATE INDEX IF NOT EXISTS tg_fwd_index_date ON tg_fwd_index (tg_date, sender_kind);
CREATE INDEX IF NOT EXISTS tg_fwd_index_media ON tg_fwd_index (media_uid, tg_date);
CREATE INDEX IF NOT EXISTS tg_fwd_index_server ON tg_fwd_index (wx_thread, wx_server);
CREATE TABLE IF NOT EXISTS moment_notices (
    notice_id  TEXT PRIMARY KEY,
    moment_id  TEXT NOT NULL,
    comment_id TEXT NOT NULL DEFAULT '',
    tg_chat    INTEGER NOT NULL,
    tg_msg     INTEGER NOT NULL,
    tg_text    TEXT NOT NULL DEFAULT '',
    removed    INTEGER NOT NULL DEFAULT 0,
    deleted    INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS moment_notices_comment ON moment_notices (moment_id, comment_id);
CREATE TABLE IF NOT EXISTS tg_outbox (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key   TEXT NOT NULL,
    kind          TEXT NOT NULL,
    dedupe_key    TEXT NOT NULL DEFAULT '',
    payload_json  TEXT NOT NULL,
    created_at    REAL NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL,
    last_error    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS tg_outbox_session ON tg_outbox (session_key, id);
CREATE INDEX IF NOT EXISTS tg_outbox_retry ON tg_outbox (next_retry_at, id);
CREATE INDEX IF NOT EXISTS tg_outbox_dedupe ON tg_outbox (dedupe_key) WHERE dedupe_key != '';
CREATE TABLE IF NOT EXISTS sticker_packs (
    short_name  TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    alias       TEXT NOT NULL,
    volume      INTEGER NOT NULL DEFAULT 1,
    title       TEXT NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    is_full     INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL,
    UNIQUE (kind, alias, volume)
);
CREATE INDEX IF NOT EXISTS sticker_packs_kind_alias ON sticker_packs (kind, alias, volume);
CREATE TABLE IF NOT EXISTS sticker_pack_items (
    short_name     TEXT NOT NULL,
    content_hash   TEXT NOT NULL,
    file_id        TEXT NOT NULL,
    file_unique_id TEXT NOT NULL DEFAULT '',
    tg_doc_id      INTEGER NOT NULL DEFAULT 0,
    sticker_format TEXT NOT NULL,
    emoji          TEXT NOT NULL DEFAULT '😊',
    created_at     INTEGER NOT NULL,
    PRIMARY KEY (short_name, content_hash)
);
CREATE INDEX IF NOT EXISTS sticker_pack_items_hash ON sticker_pack_items (content_hash);
CREATE INDEX IF NOT EXISTS sticker_pack_items_uid ON sticker_pack_items (file_unique_id) WHERE file_unique_id != '';
CREATE INDEX IF NOT EXISTS sticker_pack_items_doc ON sticker_pack_items (tg_doc_id) WHERE tg_doc_id != 0;
"""


class Store:
    """Lossless SQLite state store compatible with legacy `bridge.db`."""

    _OUTBOX_DROP_STATS_KEY = "tg_outbox_drop_stats"

    def __init__(
        self,
        path: Path | str,
        *,
        max_sent: int = SENT_MAX_ROWS,
        max_msgmap: int = MSGMAP_MAX_ROWS,
        max_articles: int = ARTICLES_MAX_ROWS,
        max_histories: int = HISTORIES_MAX_ROWS,
        max_red_packets: int = RED_PACKETS_MAX_ROWS,
        max_moment_notices: int = MOMENT_NOTICES_MAX_ROWS,
        prune_interval: int = PRUNE_EVERY_WRITES,
    ):
        db_path = Path(path)
        if str(db_path) != ":memory:":
            db_path.parent.mkdir(parents=True, exist_ok=True)
        self.path = db_path
        self.db = sqlite3.connect(str(db_path), isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA cache_size=-4096")
        self.db.execute("PRAGMA journal_size_limit=4194304")
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.executescript(SCHEMA)

        # Additive-only migrations for older legacy bridge.db schemas
        mn_cols = {r[1] for r in self.db.execute("PRAGMA table_info(moment_notices)").fetchall()}
        if "deleted" not in mn_cols:
            self.db.execute("ALTER TABLE moment_notices ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0")
        rp_cols = {r[1] for r in self.db.execute("PRAGMA table_info(red_packets)").fetchall()}
        if "claimed_cents" not in rp_cols:
            self.db.execute("ALTER TABLE red_packets ADD COLUMN claimed_cents INTEGER NOT NULL DEFAULT 0")
        if "inline_msg_json" not in rp_cols:
            self.db.execute("ALTER TABLE red_packets ADD COLUMN inline_msg_json TEXT NOT NULL DEFAULT ''")
        th_cols = {r[1] for r in self.db.execute("PRAGMA table_info(threads)").fetchall()}
        if "title_custom" not in th_cols:
            self.db.execute("ALTER TABLE threads ADD COLUMN title_custom INTEGER NOT NULL DEFAULT 0")
        tp_cols = {r[1] for r in self.db.execute("PRAGMA table_info(topics)").fetchall()}
        if "title_custom" not in tp_cols:
            self.db.execute("ALTER TABLE topics ADD COLUMN title_custom INTEGER NOT NULL DEFAULT 0")

        self._cache_seq = 0
        self._closed = False
        self._max_sent = max(0, int(max_sent))
        self._max_msgmap = max(0, int(max_msgmap))
        self._max_articles = max(0, int(max_articles))
        self._max_histories = max(0, int(max_histories))
        self._max_red_packets = max(0, int(max_red_packets))
        self._max_moment_notices = max(0, int(max_moment_notices))
        self._prune_interval = max(0, int(prune_interval))
        self._write_count = 0
        self._prune_skip: dict[str, tuple[int, int]] = {}
        self._webview_sig_salt: str | None = None
        self._history_sig_salt: str | None = None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self.db.close()

    def shrink_memory(self) -> None:
        if self._closed or self.db.in_transaction:
            return
        with contextlib.suppress(Exception):
            self.db.execute("PRAGMA shrink_memory")

    @contextlib.contextmanager
    def _tx(self):
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        else:
            if self.db.in_transaction:
                self.db.execute("COMMIT")

    # --- bounded row pruning ----------------------------------------------
    def _table_may_exceed(self, table: str, keep: int) -> bool:
        if keep <= 0:
            return False
        bounds = self.db.execute(f"SELECT MIN(rowid), MAX(rowid) FROM {table}").fetchone()
        if not bounds or bounds[0] is None:
            self._prune_skip.pop(table, None)
            return False
        min_id, max_id = int(bounds[0]), int(bounds[1])
        if max_id - min_id < keep:
            self._prune_skip.pop(table, None)
            return False
        skip = self._prune_skip.get(table)
        if skip is not None:
            checked_max_id, checked_count = skip
            if checked_count + max(0, max_id - checked_max_id) <= keep:
                return False
        return True

    def _prune_table(self, table: str, keep: int) -> int:
        if not self._table_may_exceed(table, keep):
            return 0
        row = self.db.execute(
            f"SELECT rowid FROM {table} ORDER BY rowid DESC LIMIT 1 OFFSET ?",
            (keep - 1,),
        ).fetchone()
        if not row:
            cnt_row = self.db.execute(f"SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM {table}").fetchone()
            actual_count = int(cnt_row[0]) if cnt_row else 0
            max_id = int(cnt_row[1]) if cnt_row else 0
            self._prune_skip[table] = (max_id, actual_count)
            return 0
        cur = self.db.execute(f"DELETE FROM {table} WHERE rowid < ?", (row[0],))
        deleted = max(0, cur.rowcount)
        max_row = self.db.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {table}").fetchone()
        max_id = int(max_row[0]) if max_row else 0
        self._prune_skip[table] = (max_id, keep)
        return deleted

    def prune_ephemeral_kv(
        self,
        *,
        now: float | None = None,
        max_age_seconds: float = EPHEMERAL_KV_TTL_SEC,
        max_entries: int = EPHEMERAL_KV_MAX_ROWS,
    ) -> int:
        """Bound `pay:*`, `freq:*`, and `freq_id:*` ephemeral `kv` rows by TTL and row count."""
        ts = float(time.time()) if now is None else float(now)
        cutoff = ts - max(0.0, float(max_age_seconds))
        limit = max(0, int(max_entries))
        keys_to_delete: list[str] = []

        for prefix in ("pay:", "freq:", "paycard:"):
            rows = self.db.execute(
                "SELECT key, value FROM kv WHERE key LIKE ? ORDER BY rowid DESC",
                (f"{prefix}%",),
            ).fetchall()
            kept = 0
            for key, raw_val in rows:
                expired = False
                if max_age_seconds > 0 and raw_val:
                    try:
                        parsed = json.loads(raw_val)
                        if isinstance(parsed, dict):
                            created = float(parsed.get("created_at") or 0.0)
                            if created > 0 and created < cutoff:
                                expired = True
                    except (TypeError, ValueError):
                        pass
                if expired or (limit > 0 and kept >= limit):
                    keys_to_delete.append(str(key))
                else:
                    kept += 1

        # Drop orphaned `freq_id:*` indices pointing to deleted or missing `freq:<tok>` entries
        freq_id_rows = self.db.execute("SELECT key, value FROM kv WHERE key LIKE 'freq_id:%'").fetchall()
        if freq_id_rows:
            del_set = set(keys_to_delete)
            live_freq = {
                str(r[0])[5:]
                for r in self.db.execute("SELECT key FROM kv WHERE key LIKE 'freq:%'").fetchall()
                if str(r[0]) not in del_set
            }
            for fid_key, tok in freq_id_rows:
                if str(tok) not in live_freq:
                    keys_to_delete.append(str(fid_key))

        if not keys_to_delete:
            return 0
        with self._tx():
            self.db.executemany("DELETE FROM kv WHERE key=?", ((k,) for k in keys_to_delete))
        return len(keys_to_delete)

    def prune(
        self,
        *,
        max_sent: int | None = None,
        max_msgmap: int | None = None,
        max_articles: int | None = None,
        max_histories: int | None = None,
        max_red_packets: int | None = None,
        max_moment_notices: int | None = None,
    ) -> dict[str, int]:
        limits = (
            ("sent", self._max_sent if max_sent is None else max(0, int(max_sent))),
            ("msgmap", self._max_msgmap if max_msgmap is None else max(0, int(max_msgmap))),
            ("tg_fwd_index", self._max_msgmap if max_msgmap is None else max(0, int(max_msgmap))),
            ("articles", self._max_articles if max_articles is None else max(0, int(max_articles))),
            ("chat_histories", self._max_histories if max_histories is None else max(0, int(max_histories))),
            ("red_packets", self._max_red_packets if max_red_packets is None else max(0, int(max_red_packets))),
            (
                "moment_notices",
                self._max_moment_notices if max_moment_notices is None else max(0, int(max_moment_notices)),
            ),
        )
        candidates = [(t, k) for t, k in limits if self._table_may_exceed(t, k)]
        removed = {t: 0 for t, _ in limits}
        if candidates:
            with self._tx():
                for table, keep in candidates:
                    removed[table] = self._prune_table(table, keep)
        removed["kv_ephemeral"] = self.prune_ephemeral_kv()
        return removed

    def _maybe_prune(self) -> None:
        self._write_count += 1
        if self._prune_interval > 0 and self._write_count >= self._prune_interval:
            self._write_count = 0
            self.prune()

    # --- kv ---------------------------------------------------------------
    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def delete(self, key: str) -> None:
        self.db.execute("DELETE FROM kv WHERE key=?", (key,))

    def get_int(self, key: str) -> int | None:
        raw = self.get(key)
        if raw is None or raw == "":
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def set_int(self, key: str, value: int) -> None:
        self.set(key, str(int(value)))

    # --- well-known kv helpers --------------------------------------------
    def get_wechatd_cursor(self) -> int:
        """Return the wechatd integer SSE cursor (distinct from legacy `cursor`!)."""
        val = self.get_int(WECHATD_CURSOR_KEY)
        return max(0, val) if val is not None else 0

    def set_wechatd_cursor(self, cursor: int) -> None:
        self.set_int(WECHATD_CURSOR_KEY, max(0, int(cursor)))

    @property
    def owner(self) -> int | None:
        return self.get_int("owner")

    @owner.setter
    def owner(self, user_id: int) -> None:
        self.set_int("owner", user_id)

    def get_webview_sig_salt(self) -> str:
        """Return rotatable salt for Moments/Directory/Contact WebView signatures ('' if never rotated)."""
        if self._webview_sig_salt is None:
            self._webview_sig_salt = self.get("webview_sig_salt") or ""
        return self._webview_sig_salt

    def rotate_webview_sig_salt(self) -> str:
        """Generate and persist a fresh 128-bit hex salt for Mini App WebView signatures."""
        new_salt = secrets.token_hex(16)
        self.set("webview_sig_salt", new_salt)
        self._webview_sig_salt = new_salt
        return new_salt

    def get_history_sig_salt(self) -> str:
        """Return rotatable salt for 49/19 combined chat history web links ('' if never rotated)."""
        if self._history_sig_salt is None:
            self._history_sig_salt = self.get("history_sig_salt") or ""
        return self._history_sig_salt

    def rotate_history_sig_salt(self) -> str:
        """Generate and persist a fresh 128-bit hex salt for 49/19 combined chat history web links."""
        new_salt = secrets.token_hex(16)
        self.set("history_sig_salt", new_salt)
        self._history_sig_salt = new_salt
        return new_salt

    def _get_forum_slot(self, key: str) -> int | None:
        val = self.get_int(key)
        return val if (val is not None and val < 0) else None

    def disable_forum_slot(self, key: str) -> None:
        """Mark a forum slot explicitly disabled ('0') so config.toml does not re-seed it on restart."""
        self.set_int(key, 0)

    def seed_forum_slot_if_unset(self, key: str, chat_id: int | None) -> None:
        """Seed a forum slot from config.toml only when unset and not colliding with another slot."""
        if chat_id is None or int(chat_id) >= 0:
            return
        if self.get(key) is not None:
            return
        cid = int(chat_id)
        for other_key in ("forum_chat", "main_forum_chat", "oa_forum_chat"):
            if other_key != key and self._get_forum_slot(other_key) == cid:
                import logging

                logging.getLogger(__name__).warning(
                    "Skipping config.toml seed [bridge].%s=%s because %s already uses that supergroup ID",
                    key,
                    cid,
                    other_key,
                )
                return
        self.set_int(key, cid)

    @property
    def forum_chat(self) -> int | None:
        return self._get_forum_slot("forum_chat")

    @forum_chat.setter
    def forum_chat(self, chat_id: int | None) -> None:
        if chat_id is None:
            self.delete("forum_chat")
        else:
            self.set_int("forum_chat", chat_id)

    @property
    def main_forum_chat(self) -> int | None:
        return self._get_forum_slot("main_forum_chat")

    @main_forum_chat.setter
    def main_forum_chat(self, chat_id: int | None) -> None:
        if chat_id is None:
            self.delete("main_forum_chat")
        else:
            self.set_int("main_forum_chat", chat_id)

    @property
    def oa_forum_chat(self) -> int | None:
        return self._get_forum_slot("oa_forum_chat")

    @oa_forum_chat.setter
    def oa_forum_chat(self, chat_id: int | None) -> None:
        if chat_id is None:
            self.delete("oa_forum_chat")
        else:
            self.set_int("oa_forum_chat", chat_id)

    def get_mode(self, default: str = "groups") -> str:
        val = (self.get("mode") or "").strip().lower()
        return val if val in ("groups", "topics") else default

    def set_mode(self, mode: str) -> None:
        mode = mode.strip().lower()
        if mode not in ("groups", "topics"):
            raise ValueError(f"Unsupported mode: {mode!r}")
        self.set("mode", mode)

    # --- threads (groups mode) --------------------------------------------
    def chat_for_thread(self, wx_thread: str) -> int | None:
        row = self.db.execute("SELECT tg_chat FROM threads WHERE wx_thread=?", (wx_thread,)).fetchone()
        return int(row[0]) if row else None

    def thread_for_chat(self, tg_chat: int) -> str | None:
        row = self.db.execute("SELECT wx_thread FROM threads WHERE tg_chat=?", (int(tg_chat),)).fetchone()
        return str(row[0]) if row else None

    def link(self, wx_thread: str, tg_chat: int, title: str) -> None:
        with self._tx():
            self.db.execute("DELETE FROM threads WHERE wx_thread=? OR tg_chat=?", (wx_thread, int(tg_chat)))
            self.db.execute(
                "INSERT INTO threads(wx_thread,tg_chat,title,created_at) VALUES(?,?,?,?)",
                (wx_thread, int(tg_chat), title, int(time.time())),
            )

    def unlink(self, wx_thread: str) -> None:
        self.db.execute("DELETE FROM threads WHERE wx_thread=?", (wx_thread,))

    def migrate_chat(self, old_chat: int, new_chat: int) -> None:
        with self._tx():
            self.db.execute("UPDATE threads SET tg_chat=? WHERE tg_chat=?", (int(new_chat), int(old_chat)))
            self.db.execute("UPDATE topics SET tg_chat=? WHERE tg_chat=?", (int(new_chat), int(old_chat)))
            self.db.execute("UPDATE msgmap SET tg_chat=? WHERE tg_chat=?", (int(new_chat), int(old_chat)))
            self.db.execute("UPDATE tg_fwd_index SET tg_chat=? WHERE tg_chat=?", (int(new_chat), int(old_chat)))
            self.db.execute("UPDATE moment_notices SET tg_chat=? WHERE tg_chat=?", (int(new_chat), int(old_chat)))

    def linked_chats(self) -> set[int]:
        return {int(r[0]) for r in self.db.execute("SELECT tg_chat FROM threads")}

    def list_threads(self) -> list[tuple[str, int, str, int]]:
        return [
            (str(r[0]), int(r[1]), str(r[2]), int(r[3]))
            for r in self.db.execute(
                "SELECT wx_thread, tg_chat, COALESCE(title, ''), created_at FROM threads ORDER BY created_at DESC"
            )
        ]

    def update_title(self, wx_thread: str, title: str, *, reset_custom: bool = False) -> None:
        if reset_custom:
            self.db.execute("UPDATE threads SET title=?, title_custom=0 WHERE wx_thread=?", (title, wx_thread))
        else:
            self.db.execute("UPDATE threads SET title=? WHERE wx_thread=?", (title, wx_thread))

    def is_thread_title_custom(self, wx_thread: str) -> bool:
        row = self.db.execute(
            "SELECT COALESCE(title_custom, 0) FROM threads WHERE wx_thread=?",
            (wx_thread,),
        ).fetchone()
        return bool(int(row[0])) if row else False

    def set_thread_title_custom(self, wx_thread: str, custom: bool) -> None:
        self.db.execute(
            "UPDATE threads SET title_custom=? WHERE wx_thread=?",
            (1 if custom else 0, wx_thread),
        )

    def thread_created_at(self, wx_thread: str) -> int | None:
        row = self.db.execute("SELECT created_at FROM threads WHERE wx_thread=?", (wx_thread,)).fetchone()
        return int(row[0]) if row else None

    def thread_title(self, wx_thread: str) -> str | None:
        row = self.db.execute(
            "SELECT COALESCE(title, '') FROM threads WHERE wx_thread=?", (wx_thread,)
        ).fetchone()
        return str(row[0]) if row else None

    # --- topics (topics mode & oaforum) -----------------------------------
    def topic_for_thread(self, wx_thread: str) -> tuple[int, int] | None:
        row = self.db.execute("SELECT tg_chat, tg_topic FROM topics WHERE wx_thread=?", (wx_thread,)).fetchone()
        return (int(row[0]), int(row[1])) if row else None

    def thread_for_topic(self, tg_chat: int, tg_topic: int) -> str | None:
        row = self.db.execute(
            "SELECT wx_thread FROM topics WHERE tg_chat=? AND tg_topic=?",
            (int(tg_chat), int(tg_topic)),
        ).fetchone()
        return str(row[0]) if row else None

    def thread_for_topic_group(self, tg_chat: int) -> str | None:
        return self.thread_for_topic(tg_chat, 0)

    def link_topic(self, wx_thread: str, tg_chat: int, tg_topic: int, title: str) -> None:
        with self._tx():
            self.db.execute(
                "DELETE FROM topics WHERE wx_thread=? OR (tg_chat=? AND tg_topic=?)",
                (wx_thread, int(tg_chat), int(tg_topic)),
            )
            self.db.execute(
                "INSERT INTO topics(wx_thread,tg_chat,tg_topic,title,created_at) VALUES(?,?,?,?,?)",
                (wx_thread, int(tg_chat), int(tg_topic), title, int(time.time())),
            )

    def link_topic_group(self, wx_thread: str, tg_chat: int, title: str) -> None:
        self.link_topic(wx_thread, tg_chat, 0, title)

    def unlink_topic(self, wx_thread: str) -> None:
        self.db.execute("DELETE FROM topics WHERE wx_thread=?", (wx_thread,))

    def list_topics(self, tg_chat: int) -> list[tuple[str, int, str, int]]:
        return [
            (str(r[0]), int(r[1]), str(r[2]), int(r[3]))
            for r in self.db.execute(
                "SELECT wx_thread, tg_topic, COALESCE(title, ''), created_at FROM topics "
                "WHERE tg_chat=? AND tg_topic > 0 ORDER BY created_at DESC",
                (int(tg_chat),),
            )
        ]

    def list_all_topics(self) -> list[tuple[str, int, int, str, int]]:
        return [
            (str(r[0]), int(r[1]), int(r[2]), str(r[3]), int(r[4]))
            for r in self.db.execute(
                "SELECT wx_thread, tg_chat, tg_topic, COALESCE(title, ''), created_at FROM topics "
                "ORDER BY created_at DESC"
            )
        ]

    def list_topic_groups(self) -> list[tuple[str, int, str, int]]:
        return [
            (str(r[0]), int(r[1]), str(r[2]), int(r[3]))
            for r in self.db.execute(
                "SELECT wx_thread, tg_chat, COALESCE(title, ''), created_at FROM topics "
                "WHERE tg_topic = 0 ORDER BY created_at DESC"
            )
        ]

    def update_topic_title(self, wx_thread: str, title: str, *, reset_custom: bool = False) -> None:
        if reset_custom:
            self.db.execute("UPDATE topics SET title=?, title_custom=0 WHERE wx_thread=?", (title, wx_thread))
        else:
            self.db.execute("UPDATE topics SET title=? WHERE wx_thread=?", (title, wx_thread))

    def is_topic_title_custom(self, wx_thread: str) -> bool:
        row = self.db.execute(
            "SELECT COALESCE(title_custom, 0) FROM topics WHERE wx_thread=?",
            (wx_thread,),
        ).fetchone()
        return bool(int(row[0])) if row else False

    def set_topic_title_custom(self, wx_thread: str, custom: bool) -> None:
        self.db.execute(
            "UPDATE topics SET title_custom=? WHERE wx_thread=?",
            (1 if custom else 0, wx_thread),
        )

    def topic_created_at(self, wx_thread: str) -> int | None:
        row = self.db.execute("SELECT created_at FROM topics WHERE wx_thread=?", (wx_thread,)).fetchone()
        return int(row[0]) if row else None

    def topic_title(self, wx_thread: str) -> str | None:
        row = self.db.execute(
            "SELECT COALESCE(title, '') FROM topics WHERE wx_thread=?", (wx_thread,)
        ).fetchone()
        return str(row[0]) if row else None

    def count_topics_by_chat(self) -> dict[int, int]:
        return {
            int(r[0]): int(r[1])
            for r in self.db.execute(
                "SELECT tg_chat, COUNT(*) FROM topics WHERE tg_topic > 0 GROUP BY tg_chat"
            ).fetchall()
        }

    def link_title(
        self,
        wx_thread: str,
        *,
        topics: bool,
        forum_chat: int | None = None,
        main_forum_chat: int | None = None,
        oa_forum_chat: int | None = None,
        is_official_account: bool = False,
    ) -> str:
        eff_main = self.main_forum_chat if main_forum_chat is None else main_forum_chat
        active_forums: set[int] = set()
        if topics and forum_chat:
            active_forums.add(forum_chat)
        if topics and eff_main:
            active_forums.add(eff_main)
        if oa_forum_chat:
            active_forums.add(oa_forum_chat)
        if active_forums or topics:
            row = self.db.execute(
                "SELECT tg_chat, tg_topic, COALESCE(title, '') FROM topics WHERE wx_thread=?",
                (wx_thread,),
            ).fetchone()
            if row:
                tg_chat, tg_topic, title = int(row[0]), int(row[1]), str(row[2])
                if tg_topic > 0 and tg_chat in active_forums:
                    return title
                if topics and tg_topic == 0 and tg_chat not in active_forums:
                    return title
        if not topics and not (oa_forum_chat and is_official_account):
            title = self.thread_title(wx_thread)
            if title is not None:
                return title
        return ""

    # --- msgmap & sent ----------------------------------------------------
    @staticmethod
    def _norm_id(value: str | int | None) -> str | None:
        if value is None:
            return None
        s = str(value).strip()
        return None if s in ("", "0") else s

    def forget_messages(self, tg_chat: int, wx_thread: str) -> None:
        self.db.execute("DELETE FROM msgmap WHERE tg_chat=? AND wx_thread=?", (int(tg_chat), wx_thread))

    def unmap_messages(self, tg_chat: int, tg_msgs: list[int], side: str | None = None) -> None:
        if not tg_msgs:
            return
        marks = ",".join("?" for _ in tg_msgs)
        if side is None:
            self.db.execute(
                f"DELETE FROM msgmap WHERE tg_chat=? AND tg_msg IN ({marks})",
                (int(tg_chat), *[int(m) for m in tg_msgs]),
            )
        else:
            self.db.execute(
                f"DELETE FROM msgmap WHERE tg_chat=? AND side=? AND tg_msg IN ({marks})",
                (int(tg_chat), side, *[int(m) for m in tg_msgs]),
            )

    def map_message(
        self,
        tg_chat: int,
        side: str,
        tg_msg: int,
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | None,
    ) -> None:
        norm_msg = self._norm_id(wx_msg)
        norm_srv = self._norm_id(wx_server)
        self.db.execute(
            "INSERT INTO msgmap(tg_chat,side,tg_msg,wx_thread,wx_msg,wx_server) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(tg_chat,side,tg_msg) DO UPDATE SET "
            "wx_msg=COALESCE(excluded.wx_msg,wx_msg), "
            "wx_server=COALESCE(excluded.wx_server,wx_server)",
            (int(tg_chat), side, int(tg_msg), wx_thread, norm_msg, norm_srv),
        )
        self._maybe_prune()

    def wx_entry_for_tg(
        self, tg_chat: int, tg_msg: int, side: str = "user"
    ) -> tuple[str, str | None, str | None] | None:
        sides = ("user", "bot") if side == "user" and int(tg_chat) < -1000000000000 else (side,)
        for s in sides:
            row = self.db.execute(
                "SELECT wx_thread, wx_msg, wx_server FROM msgmap WHERE tg_chat=? AND side=? AND tg_msg=?",
                (int(tg_chat), s, int(tg_msg)),
            ).fetchone()
            if row:
                return str(row[0]), row[1], row[2]
        return None

    def wx_for_tg(self, tg_chat: int, tg_msg: int, side: str = "user") -> tuple[str | None, str | None] | None:
        entry = self.wx_entry_for_tg(tg_chat, tg_msg, side)
        return (entry[1], entry[2]) if entry else None

    def lookup_tg_delete(
        self,
        tg_chat: int | None,
        tg_msg: int,
        side: str = "user",
    ) -> tuple[int, str, str | None, str | None] | None:
        """Find `(tg_chat, wx_thread, wx_msg, wx_server)` for a deleted Telegram message."""
        alt_side = "bot" if side == "user" else "user"
        if tg_chat is not None:
            for s in (side, alt_side):
                row = self.db.execute(
                    "SELECT tg_chat, wx_thread, wx_msg, wx_server FROM msgmap WHERE tg_chat=? AND side=? AND tg_msg=?",
                    (int(tg_chat), s, int(tg_msg)),
                ).fetchone()
                if row:
                    return int(row[0]), str(row[1]), row[2], row[3]
            return None

        for s in (side, alt_side):
            rows = self.db.execute(
                "SELECT tg_chat, wx_thread, wx_msg, wx_server FROM msgmap "
                "WHERE side=? AND tg_msg=? AND tg_chat < 0 AND tg_chat > -1000000000000",
                (s, int(tg_msg)),
            ).fetchall()
            if len(rows) == 1:
                r = rows[0]
                return int(r[0]), str(r[1]), r[2], r[3]
        return None

    @classmethod
    def _svr_id_variants(cls, value: str | int | None) -> tuple[str, ...]:
        norm = cls._norm_id(value)
        if not norm:
            return ()
        is_int = (norm[0] == "-" and len(norm) > 1 and norm[1:].isdigit()) or norm.isdigit()
        if not is_int:
            return (norm,)
        val = int(norm, 10)
        if (1 << 63) <= val < (1 << 64):
            alt = str(val - (1 << 64))
            return (norm, alt) if alt != norm else (norm,)
        if -(1 << 63) <= val < 0:
            alt = str(val + (1 << 64))
            return (norm, alt) if alt != norm else (norm,)
        return (norm,)

    def tg_msgs_for_wx(
        self,
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | None,
        side: str = "bot",
        tg_chat: int | None = None,
    ) -> tuple[int, list[int]] | None:
        in_chat, chat_args = ("", ()) if tg_chat is None else (" AND tg_chat=?", (int(tg_chat),))
        norm_msg = self._norm_id(wx_msg)
        lookup_groups: list[tuple[str, tuple[str, ...]]] = [
            ("wx_server", self._svr_id_variants(wx_server)),
            ("wx_msg", (norm_msg,) if norm_msg else ()),
        ]
        for col, vals in lookup_groups:
            if not vals:
                continue
            where_col = f"{col}=?" if len(vals) == 1 else f"{col} IN ({','.join('?' for _ in vals)})"
            rows = self.db.execute(
                f"SELECT tg_chat, tg_msg FROM msgmap WHERE wx_thread=? AND {where_col} AND side=?{in_chat} "
                "ORDER BY tg_msg",
                (wx_thread, *vals, side, *chat_args),
            ).fetchall()
            if rows:
                target_chat = int(rows[0][0])
                return target_chat, [int(r[1]) for r in rows if int(r[0]) == target_chat]
            if side == "bot":
                rows = self.db.execute(
                    f"SELECT tg_chat, tg_msg FROM msgmap WHERE wx_thread=? AND {where_col} AND side='user' "
                    f"AND tg_chat < -1000000000000{in_chat} ORDER BY tg_msg",
                    (wx_thread, *vals, *chat_args),
                ).fetchall()
                if rows:
                    target_chat = int(rows[0][0])
                    return target_chat, [int(r[1]) for r in rows if int(r[0]) == target_chat]
        return None

    def tg_for_wx(
        self,
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | None,
        side: str = "bot",
        tg_chat: int | None = None,
    ) -> tuple[int, int] | None:
        hit = self.tg_msgs_for_wx(wx_thread, wx_msg, wx_server, side=side, tg_chat=tg_chat)
        return (hit[0], hit[1][0]) if hit else None

    def latest_tg_msg(self, tg_chat: int, wx_thread: str | None = None) -> int | None:
        """Return the highest Telegram message ID recorded for `(tg_chat[, wx_thread])`, or None."""
        if wx_thread:
            row = self.db.execute(
                "SELECT MAX(tg_msg) FROM msgmap WHERE tg_chat=? AND wx_thread=?",
                (int(tg_chat), wx_thread),
            ).fetchone()
        else:
            row = self.db.execute(
                "SELECT MAX(tg_msg) FROM msgmap WHERE tg_chat=?",
                (int(tg_chat),),
            ).fetchone()
        val = row[0] if row else None
        return int(val) if val is not None and int(val) > 0 else None

    def find_tg_msgs_by_wx_server(self, wx_server: str | None, *, limit: int = 8) -> list[tuple[int, str, int]]:
        """Find `(tg_chat, side, tg_msg)` mappings matching a WeChat `svr_id` across `msgmap` and `tg_fwd_index`."""
        variants = self._svr_id_variants(wx_server)
        if not variants:
            return []
        where_col = "wx_server=?" if len(variants) == 1 else f"wx_server IN ({','.join('?' for _ in variants)})"
        seen: set[tuple[int, str, int]] = set()
        out: list[tuple[int, str, int]] = []
        for sql in (
            f"SELECT tg_chat, side, tg_msg FROM msgmap WHERE {where_col} ORDER BY rowid DESC LIMIT ?",
            f"SELECT tg_chat, side, tg_msg FROM tg_fwd_index WHERE {where_col} ORDER BY rowid DESC LIMIT ?",
        ):
            for row in self.db.execute(sql, (*variants, max(1, int(limit)))).fetchall():
                item = (int(row[0]), str(row[1]), int(row[2]))
                if item not in seen:
                    seen.add(item)
                    out.append(item)
        return out

    def seen_wx_msg(
        self,
        wx_msg: str | None,
        wx_server: str | int | None = None,
        *,
        wx_thread: str | None = None,
    ) -> bool:
        norm_msg = self._norm_id(wx_msg)
        norm_srv = self._norm_id(wx_server)
        if not norm_msg and not norm_srv:
            return False
        if norm_srv:
            if wx_thread:
                if (
                    self.db.execute(
                        "SELECT 1 FROM msgmap WHERE wx_thread=? AND wx_server=? LIMIT 1",
                        (wx_thread, norm_srv),
                    ).fetchone()
                    is not None
                ):
                    return True
            elif (
                self.db.execute("SELECT 1 FROM msgmap WHERE wx_server=? LIMIT 1", (norm_srv,)).fetchone() is not None
            ):
                return True
            if norm_msg:
                return (
                    self.db.execute(
                        "SELECT 1 FROM msgmap WHERE wx_msg=? AND wx_server IS NULL LIMIT 1",
                        (norm_msg,),
                    ).fetchone()
                    is not None
                )
            return False
        assert norm_msg is not None
        return self.db.execute("SELECT 1 FROM msgmap WHERE wx_msg=? LIMIT 1", (norm_msg,)).fetchone() is not None

    def add_sent(
        self,
        wx_thread: str,
        wx_server: str | int | None,
        wx_msg: str | None = None,
    ) -> None:
        norm_srv = self._norm_id(wx_server)
        norm_msg = self._norm_id(wx_msg)
        if not norm_srv and not norm_msg:
            return
        if norm_srv:
            self.db.execute("INSERT OR IGNORE INTO sent(wx_thread,wx_server) VALUES(?,?)", (wx_thread, norm_srv))
        if norm_msg:
            self.db.execute(
                "INSERT OR IGNORE INTO sent(wx_thread,wx_server) VALUES(?,?)",
                (wx_thread, f"uid:{norm_msg}"),
            )
        self._maybe_prune()

    def is_sent(
        self,
        wx_thread: str,
        wx_server: str | int | None,
        wx_msg: str | None = None,
    ) -> bool:
        norm_srv = self._norm_id(wx_server)
        if norm_srv and (
            self.db.execute("SELECT 1 FROM sent WHERE wx_thread=? AND wx_server=?", (wx_thread, norm_srv)).fetchone()
            is not None
        ):
            return True
        norm_msg = self._norm_id(wx_msg)
        if norm_msg and (
            self.db.execute(
                "SELECT 1 FROM sent WHERE wx_thread=? AND wx_server=?",
                (wx_thread, f"uid:{norm_msg}"),
            ).fetchone()
            is not None
        ):
            if norm_srv and (
                self.db.execute(
                    "SELECT 1 FROM msgmap WHERE wx_thread=? AND wx_msg=? AND wx_server IS NOT NULL AND wx_server!=? LIMIT 1",
                    (wx_thread, norm_msg, norm_srv),
                ).fetchone()
                is not None
            ):
                # Chat was cleared and SQLite reused local_id for a brand-new svr_id; stale uid: marker does not apply.
                return False
            return True
        return False

    def backfill_wx_server(
        self,
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | int | None,
    ) -> bool:
        """Backfill server-assigned `wx_server` onto rows initially recorded with pending `svr_id='0'`."""
        norm_msg = self._norm_id(wx_msg)
        norm_srv = self._norm_id(wx_server)
        if not wx_thread or not norm_msg or not norm_srv:
            return False
        was_sent = self.is_sent(wx_thread, None, norm_msg)
        with self._tx():
            if was_sent:
                self.db.execute(
                    "INSERT OR IGNORE INTO sent(wx_thread,wx_server) VALUES(?,?)",
                    (wx_thread, norm_srv),
                )
            cur1 = self.db.execute(
                "UPDATE msgmap SET wx_server=? WHERE wx_thread=? AND wx_msg=? AND wx_server IS NULL",
                (norm_srv, wx_thread, norm_msg),
            )
            cur2 = self.db.execute(
                "UPDATE tg_fwd_index SET wx_server=? WHERE wx_thread=? AND wx_msg=? AND (wx_server IS NULL OR wx_server='')",
                (norm_srv, wx_thread, norm_msg),
            )
        return bool(was_sent or cur1.rowcount > 0 or cur2.rowcount > 0)

    def claim_echo(self, wx_thread: str, wx_server: str | int | None, wx_msg: str | None = None) -> bool:
        """Return True if this outgoing WeChat message originated from Telegram (by `svr_id` or `msg_uid`)."""
        norm_srv = self._norm_id(wx_server)
        norm_msg = self._norm_id(wx_msg)
        if not norm_srv and not norm_msg:
            return False
        if not self.is_sent(wx_thread, norm_srv, norm_msg):
            return False
        if norm_srv and norm_msg:
            with self._tx():
                self.db.execute("INSERT OR IGNORE INTO sent(wx_thread,wx_server) VALUES(?,?)", (wx_thread, norm_srv))
                self.db.execute(
                    "DELETE FROM sent WHERE wx_thread=? AND wx_server=?",
                    (wx_thread, f"uid:{norm_msg}"),
                )
                self.db.execute(
                    "UPDATE msgmap SET wx_msg=? WHERE wx_thread=? AND wx_server=? AND wx_msg IS NULL",
                    (norm_msg, wx_thread, norm_srv),
                )
                self.db.execute(
                    "UPDATE msgmap SET wx_server=? WHERE wx_thread=? AND wx_msg=? AND wx_server IS NULL",
                    (norm_srv, wx_thread, norm_msg),
                )
                self.db.execute(
                    "UPDATE tg_fwd_index SET wx_msg=? WHERE wx_thread=? AND wx_server=? AND wx_msg IS NULL",
                    (norm_msg, wx_thread, norm_srv),
                )
                self.db.execute(
                    "UPDATE tg_fwd_index SET wx_server=? WHERE wx_thread=? AND wx_msg=? AND wx_server IS NULL",
                    (norm_srv, wx_thread, norm_msg),
                )
        return True

    # --- tg_fwd_index (native Telegram Forward fingerprint index) ---------
    @staticmethod
    def normalize_fwd_text_hash(text: str | None) -> str:
        s = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not s:
            return ""
        return hashlib.sha256(s.encode("utf-8")).hexdigest()[:32]

    def index_tg_forward(
        self,
        tg_chat: int,
        side: str,
        tg_msg: int,
        *,
        tg_date: int,
        sender_kind: str,
        media_uid: str = "",
        text_hash: str = "",
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | None,
    ) -> None:
        """Record fingerprint metadata for a bridged Telegram message so native Telegram Forwards resolve it."""
        if int(tg_date) <= 0 or not (media_uid or text_hash):
            return
        self.db.execute(
            "INSERT INTO tg_fwd_index("
            "tg_chat, side, tg_msg, tg_date, sender_kind, media_uid, text_hash, wx_thread, wx_msg, wx_server"
            ") VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(tg_chat, side, tg_msg) DO UPDATE SET "
            "tg_date=excluded.tg_date, sender_kind=excluded.sender_kind, "
            "media_uid=excluded.media_uid, text_hash=excluded.text_hash, "
            "wx_thread=excluded.wx_thread, "
            "wx_msg=COALESCE(excluded.wx_msg, wx_msg), "
            "wx_server=COALESCE(excluded.wx_server, wx_server)",
            (
                int(tg_chat),
                side,
                int(tg_msg),
                int(tg_date),
                sender_kind,
                media_uid or "",
                text_hash or "",
                wx_thread,
                self._norm_id(wx_msg),
                self._norm_id(wx_server),
            ),
        )
        self._maybe_prune()

    def lookup_native_forward(
        self,
        *,
        tg_date: int,
        sender_kind: str,
        media_uid: str = "",
        text_hash: str = "",
    ) -> list[tuple[int, int, str, str | None, str | None]]:
        """Find bridged WeChat source candidates `(tg_chat, tg_msg, wx_thread, wx_msg, wx_server)`."""
        if int(tg_date) <= 0 or not (media_uid or text_hash):
            return []
        kinds = ("bot",) if sender_kind == "bot" else (("user",) if sender_kind == "user" else ("bot", "user"))
        placeholders = ",".join("?" for _ in kinds)
        d_int = int(tg_date)

        def _dedup(rows: list[tuple[Any, ...]]) -> list[tuple[int, int, str, str | None, str | None]]:
            out: list[tuple[int, int, str, str | None, str | None]] = []
            seen: set[tuple[str, str, str]] = set()
            for r in rows:
                key = (str(r[2]), str(r[3] or ""), str(r[4] or ""))
                if key in seen:
                    continue
                seen.add(key)
                out.append((int(r[0]), int(r[1]), str(r[2]), r[3], r[4]))
            return out

        if media_uid:
            if text_hash:
                rows = self.db.execute(
                    f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                    f"WHERE tg_date=? AND sender_kind IN ({placeholders}) AND media_uid=? AND text_hash=? "
                    f"ORDER BY rowid DESC",
                    (d_int, *kinds, media_uid, text_hash),
                ).fetchall()
                if rows:
                    return _dedup(rows)
            rows = self.db.execute(
                f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                f"WHERE tg_date=? AND sender_kind IN ({placeholders}) AND media_uid=? "
                f"ORDER BY rowid DESC",
                (d_int, *kinds, media_uid),
            ).fetchall()
            if rows:
                return _dedup(rows)
            span = 5 if sender_kind == "bot" else 1
            rows = self.db.execute(
                f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                f"WHERE tg_date BETWEEN ? AND ? AND sender_kind IN ({placeholders}) AND media_uid=? "
                f"ORDER BY rowid DESC",
                (d_int - span, d_int + span, *kinds, media_uid),
            ).fetchall()
            if rows:
                return _dedup(rows)
            prefix = media_uid.split(":", 1)[0] if ":" in media_uid else ""
            media_like = f"{prefix}:%" if prefix in ("doc", "photo", "geo") else "%"
            if text_hash or sender_kind == "bot":
                rows = self.db.execute(
                    f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                    f"WHERE tg_date BETWEEN ? AND ? AND sender_kind IN ({placeholders}) "
                    f"AND media_uid != '' AND media_uid LIKE ? AND text_hash=? "
                    f"ORDER BY rowid DESC",
                    (d_int - 1, d_int + 1, *kinds, media_like, text_hash),
                ).fetchall()
                if rows:
                    return _dedup(rows)

        if text_hash:
            rows = self.db.execute(
                f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                f"WHERE tg_date=? AND sender_kind IN ({placeholders}) AND text_hash=? "
                f"ORDER BY rowid DESC",
                (d_int, *kinds, text_hash),
            ).fetchall()
            if rows:
                return _dedup(rows)
            rows = self.db.execute(
                f"SELECT tg_chat, tg_msg, wx_thread, wx_msg, wx_server FROM tg_fwd_index "
                f"WHERE tg_date BETWEEN ? AND ? AND sender_kind IN ({placeholders}) AND text_hash=? "
                f"ORDER BY rowid DESC",
                (d_int - 2, d_int + 2, *kinds, text_hash),
            ).fetchall()
            if rows:
                return _dedup(rows)

        return []

    def lookup_chat_msg_by_fingerprint(
        self,
        tg_chat: int,
        *,
        tg_date: int,
        sender_kind: str = "",
        media_uid: str = "",
        text_hash: str = "",
        wx_thread: str | None = None,
        side: str | None = None,
    ) -> tuple[str, str | None, str | None, int] | None:
        """Resolve `(wx_thread, wx_msg, wx_server, matched_tg_msg)` within `tg_chat` by message fingerprint.

        Used for Telegram Basic Groups (`-1000000000000 < tg_chat < 0`) where `bot` and `user`
        have independent `tg_msg` ID spaces for the exact same chat message.
        """
        if int(tg_date) <= 0 or not (media_uid or text_hash):
            return None
        d_int = int(tg_date)
        base_clauses = ["tg_chat=?"]
        base_params: list[Any] = [int(tg_chat)]
        if side:
            base_clauses.append("side=?")
            base_params.append(side)
        if sender_kind in ("bot", "user"):
            base_clauses.append("sender_kind=?")
            base_params.append(sender_kind)
        if wx_thread:
            base_clauses.append("wx_thread=?")
            base_params.append(wx_thread)
        base_where = " AND ".join(base_clauses)

        def _query(extra_where: str, extra_params: tuple[Any, ...]) -> tuple[str, str | None, str | None, int] | None:
            row = self.db.execute(
                f"SELECT wx_thread, wx_msg, wx_server, tg_msg FROM tg_fwd_index "
                f"WHERE {base_where} AND {extra_where} ORDER BY rowid DESC LIMIT 1",
                (*base_params, *extra_params),
            ).fetchone()
            if not row:
                return None
            return str(row[0]), row[1], row[2], int(row[3])

        if media_uid and text_hash:
            hit = _query("tg_date=? AND media_uid=? AND text_hash=?", (d_int, media_uid, text_hash))
            if hit:
                return hit
            hit = _query(
                "tg_date BETWEEN ? AND ? AND media_uid=? AND text_hash=?",
                (d_int - 2, d_int + 2, media_uid, text_hash),
            )
            if hit:
                return hit

        if media_uid:
            hit = _query("tg_date=? AND media_uid=?", (d_int, media_uid))
            if hit:
                return hit
            hit = _query("tg_date BETWEEN ? AND ? AND media_uid=?", (d_int - 2, d_int + 2, media_uid))
            if hit:
                return hit

        if text_hash:
            hit = _query("tg_date=? AND text_hash=?", (d_int, text_hash))
            if hit:
                return hit
            hit = _query("tg_date BETWEEN ? AND ? AND text_hash=?", (d_int - 2, d_int + 2, text_hash))
            if hit:
                return hit

        return None

    # --- article_cache & articles -----------------------------------------
    def article_id(self, url: str) -> str:
        row = self.db.execute("SELECT id FROM articles WHERE url=?", (url,)).fetchone()
        if row:
            return str(row[0])
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        while True:
            aid = "".join(secrets.choice(alphabet) for _ in range(16))
            try:
                self.db.execute("INSERT INTO articles(id,url,created_at) VALUES(?,?,?)", (aid, url, int(time.time())))
                self._maybe_prune()
                return aid
            except sqlite3.IntegrityError:
                row = self.db.execute("SELECT id FROM articles WHERE url=?", (url,)).fetchone()
                if row:
                    return str(row[0])

    def article_url(self, aid: str) -> str | None:
        row = self.db.execute("SELECT url FROM articles WHERE id=?", (str(aid),)).fetchone()
        return str(row[0]) if row else None

    def _next_cache_ts(self) -> int:
        self._cache_seq = max(self._cache_seq + 1, int(time.time() * 1_000_000))
        return self._cache_seq

    def get_cached_article(self, url: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT final_url, title, account, author, published, cover, description, content "
            "FROM article_cache WHERE url=?",
            (url,),
        ).fetchone()
        if not row:
            return None
        self.db.execute("UPDATE article_cache SET accessed_at=? WHERE url=?", (self._next_cache_ts(), url))
        return {
            "url": row[0],
            "title": row[1],
            "account": row[2],
            "author": row[3],
            "published": row[4],
            "cover": row[5],
            "description": row[6],
            "content": row[7],
        }

    def save_cached_article(self, url: str, data: dict[str, Any], *, max_entries: int = 500) -> None:
        now_s = int(time.time())
        now_seq = self._next_cache_ts()
        with self._tx():
            self.db.execute(
                "INSERT INTO article_cache(url, final_url, title, account, author, published, cover, description, "
                "content, fetched_at, accessed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET final_url=excluded.final_url, title=excluded.title, "
                "account=excluded.account, author=excluded.author, published=excluded.published, "
                "cover=excluded.cover, description=excluded.description, content=excluded.content, "
                "fetched_at=excluded.fetched_at, accessed_at=excluded.accessed_at",
                (
                    url,
                    data.get("url") or url,
                    data.get("title") or "",
                    data.get("account") or "",
                    data.get("author") or "",
                    int(data.get("published") or 0),
                    data.get("cover") or "",
                    data.get("description") or "",
                    data.get("content") or "",
                    now_s,
                    now_seq,
                ),
            )
            if max_entries > 0:
                self.db.execute(
                    "DELETE FROM article_cache WHERE url IN ("
                    "SELECT url FROM article_cache ORDER BY accessed_at DESC LIMIT -1 OFFSET ?)",
                    (max_entries,),
                )

    # --- chat_histories ---------------------------------------------------
    def history_id(
        self,
        wx_msg: str,
        wx_thread: str,
        wx_server: str | int | None = None,
        *,
        source_json: str = "",
    ) -> str:
        norm_srv = self._norm_id(wx_server) or ""
        row = self.db.execute(
            "SELECT id, wx_server, source_json FROM chat_histories WHERE wx_msg=?",
            (wx_msg,),
        ).fetchone()
        if row:
            if norm_srv and not row[1]:
                self.db.execute("UPDATE chat_histories SET wx_server=? WHERE id=?", (norm_srv, row[0]))
            if source_json and not row[2]:
                self.db.execute("UPDATE chat_histories SET source_json=? WHERE id=?", (source_json, row[0]))
            return str(row[0])
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        while True:
            hid = "".join(secrets.choice(alphabet) for _ in range(16))
            try:
                self.db.execute(
                    "INSERT INTO chat_histories(id, wx_msg, wx_thread, wx_server, source_json, created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (hid, wx_msg, wx_thread, norm_srv, source_json, int(time.time())),
                )
                self._maybe_prune()
                return hid
            except sqlite3.IntegrityError:
                row = self.db.execute("SELECT id FROM chat_histories WHERE wx_msg=?", (wx_msg,)).fetchone()
                if row:
                    return str(row[0])

    def get_chat_history(self, hid: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT source_json FROM chat_histories WHERE id=?",
            (str(hid),),
        ).fetchone()
        if not row or not row[0]:
            return None
        try:
            parsed = json.loads(str(row[0]))
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None

    def get_history_record(self, hid: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT id, wx_msg, wx_thread, wx_server, source_json, created_at FROM chat_histories WHERE id=?",
            (str(hid),),
        ).fetchone()
        if not row:
            return None
        ch: dict[str, Any] = {}
        if row[4]:
            try:
                parsed = json.loads(str(row[4]))
                if isinstance(parsed, dict):
                    ch = parsed
            except ValueError:
                ch = {}
        return {
            "id": str(row[0]),
            "wx_msg": str(row[1] or ""),
            "wx_thread": str(row[2] or ""),
            "wx_server": str(row[3] or ""),
            "chat_history": ch,
            "created_at": int(row[5] or 0),
        }

    # --- tg_outbox (durable retry queue) ----------------------------------
    @staticmethod
    def _outbox_row(row: tuple[Any, ...] | None) -> dict[str, Any] | None:
        if not row:
            return None
        try:
            payload = json.loads(row[4])
        except (TypeError, ValueError):
            payload = {}
        return {
            "id": int(row[0]),
            "session_key": str(row[1]),
            "kind": str(row[2]),
            "dedupe_key": str(row[3] or ""),
            "payload": payload if isinstance(payload, dict) else {},
            "created_at": float(row[5]),
            "attempts": int(row[6]),
            "next_retry_at": float(row[7]),
            "last_error": str(row[8] or ""),
        }

    def _add_outbox_drop_stats(self, *, expired: int = 0, overflow: int = 0, now: float | None = None) -> None:
        exp = max(0, int(expired))
        ovf = max(0, int(overflow))
        if exp <= 0 and ovf <= 0:
            return
        cur = self.get_outbox_drop_stats() or {
            "expired": 0,
            "overflow": 0,
            "since": float(time.time() if now is None else now),
        }
        cur["expired"] = int(cur.get("expired", 0)) + exp
        cur["overflow"] = int(cur.get("overflow", 0)) + ovf
        self.set(self._OUTBOX_DROP_STATS_KEY, json.dumps(cur, separators=(",", ":")))

    def get_outbox_drop_stats(self) -> dict[str, Any] | None:
        raw = self.get(self._OUTBOX_DROP_STATS_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        exp = max(0, int(data.get("expired") or 0))
        ovf = max(0, int(data.get("overflow") or 0))
        if exp <= 0 and ovf <= 0:
            return None
        return {"expired": exp, "overflow": ovf, "since": float(data.get("since") or 0.0)}

    def enqueue_outbox(
        self,
        session_key: str,
        kind: str,
        payload: dict[str, Any],
        *,
        dedupe_key: str = "",
        created_at: float | None = None,
        next_retry_at: float | None = None,
        last_error: str = "",
        max_items: int = 2000,
    ) -> tuple[int, int]:
        now = float(time.time()) if created_at is None else float(created_at)
        retry_at = now if next_retry_at is None else float(next_retry_at)
        skey = str(session_key or kind or "default")
        dk = str(dedupe_key or "").strip()
        pjson = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        err_s = str(last_error or "")[:500]
        limit = max(0, int(max_items))
        with self._tx():
            if dk:
                existing = self.db.execute(
                    "SELECT id FROM tg_outbox WHERE dedupe_key=? ORDER BY id ASC LIMIT 1",
                    (dk,),
                ).fetchone()
                if existing is not None:
                    return int(existing[0]), 0
            cur = self.db.execute(
                "INSERT INTO tg_outbox(session_key, kind, dedupe_key, payload_json, created_at, attempts, "
                "next_retry_at, last_error) VALUES(?, ?, ?, ?, ?, 0, ?, ?)",
                (skey, str(kind), dk, pjson, now, retry_at, err_s),
            )
            row_id = int(cur.lastrowid or 0)
            overflow_dropped = 0
            if limit > 0:
                cnt_row = self.db.execute("SELECT COUNT(*) FROM tg_outbox").fetchone()
                total = int(cnt_row[0]) if cnt_row else 0
                excess = total - limit
                if excess > 0:
                    del_cur = self.db.execute(
                        "DELETE FROM tg_outbox WHERE id IN (SELECT id FROM tg_outbox ORDER BY id ASC LIMIT ?)",
                        (excess,),
                    )
                    overflow_dropped = max(0, del_cur.rowcount)
                    if overflow_dropped > 0:
                        self._add_outbox_drop_stats(overflow=overflow_dropped, now=now)
            return row_id, overflow_dropped

    def outbox_count(self) -> int:
        row = self.db.execute("SELECT COUNT(*) FROM tg_outbox").fetchone()
        return int(row[0]) if row else 0

    def outbox_has_session(self, session_key: str) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM tg_outbox WHERE session_key=? LIMIT 1",
            (str(session_key),),
        ).fetchone()
        return row is not None

    def outbox_get(self, row_id: int) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT id, session_key, kind, dedupe_key, payload_json, created_at, attempts, next_retry_at, last_error "
            "FROM tg_outbox WHERE id=?",
            (int(row_id),),
        ).fetchone()
        return self._outbox_row(row)

    def outbox_due_heads(self, now: float | None = None, limit: int = 32) -> list[dict[str, Any]]:
        ts = float(time.time()) if now is None else float(now)
        rows = self.db.execute(
            "SELECT o.id, o.session_key, o.kind, o.dedupe_key, o.payload_json, "
            "       o.created_at, o.attempts, o.next_retry_at, o.last_error "
            "FROM tg_outbox o "
            "JOIN (SELECT session_key, MIN(id) AS min_id FROM tg_outbox GROUP BY session_key) h "
            "  ON o.id = h.min_id "
            "WHERE o.next_retry_at <= ? "
            "ORDER BY o.id ASC "
            "LIMIT ?",
            (ts, max(1, int(limit))),
        ).fetchall()
        return [rec for r in rows if (rec := self._outbox_row(r)) is not None]

    def outbox_next_retry_at(self) -> float | None:
        row = self.db.execute(
            "SELECT MIN(o.next_retry_at) "
            "FROM tg_outbox o "
            "JOIN (SELECT session_key, MIN(id) AS min_id FROM tg_outbox GROUP BY session_key) h "
            "  ON o.id = h.min_id",
        ).fetchone()
        if not row or row[0] is None:
            return None
        return float(row[0])

    def outbox_complete(self, row_id: int) -> None:
        self.db.execute("DELETE FROM tg_outbox WHERE id=?", (int(row_id),))

    def outbox_reschedule(self, row_id: int, *, next_retry_at: float, last_error: str = "") -> None:
        self.db.execute(
            "UPDATE tg_outbox SET attempts = attempts + 1, next_retry_at = ?, last_error = ? WHERE id = ?",
            (float(next_retry_at), str(last_error or "")[:500], int(row_id)),
        )

    def prune_outbox(
        self,
        now: float | None = None,
        *,
        max_age_seconds: float = 24 * 3600,
        max_items: int = 2000,
    ) -> tuple[int, int]:
        ts = float(time.time()) if now is None else float(now)
        cutoff = ts - max(0.0, float(max_age_seconds))
        limit = max(0, int(max_items))
        with self._tx():
            exp_cur = self.db.execute("DELETE FROM tg_outbox WHERE created_at < ?", (cutoff,))
            expired = max(0, exp_cur.rowcount)
            overflow = 0
            if limit > 0:
                cnt_row = self.db.execute("SELECT COUNT(*) FROM tg_outbox").fetchone()
                total = int(cnt_row[0]) if cnt_row else 0
                excess = total - limit
                if excess > 0:
                    ovf_cur = self.db.execute(
                        "DELETE FROM tg_outbox WHERE id IN (SELECT id FROM tg_outbox ORDER BY id ASC LIMIT ?)",
                        (excess,),
                    )
                    overflow = max(0, ovf_cur.rowcount)
            if expired > 0 or overflow > 0:
                self._add_outbox_drop_stats(expired=expired, overflow=overflow, now=ts)
        return expired, overflow

    # --- sticker_packs & sticker_pack_items -------------------------------
    def find_sticker_item_in_alias(self, kind: str, alias: str, content_hash: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT p.short_name, p.title, p.volume, p.count, i.file_id, i.emoji "
            "FROM sticker_pack_items i "
            "JOIN sticker_packs p ON p.short_name = i.short_name "
            "WHERE p.kind = ? AND p.alias = ? AND i.content_hash = ? "
            "LIMIT 1",
            (kind, alias, content_hash),
        ).fetchone()
        if not row:
            return None
        return {
            "short_name": str(row[0]),
            "title": str(row[1]),
            "volume": int(row[2]),
            "count": int(row[3]),
            "file_id": str(row[4]),
            "emoji": str(row[5]),
        }

    def get_active_sticker_pack(self, kind: str, alias: str, *, max_items: int = 120) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT short_name, kind, alias, volume, title, count, is_full "
            "FROM sticker_packs "
            "WHERE kind = ? AND alias = ? AND is_full = 0 AND count < ? "
            "ORDER BY volume DESC LIMIT 1",
            (kind, alias, int(max_items)),
        ).fetchone()
        if not row:
            return None
        return {
            "short_name": str(row[0]),
            "kind": str(row[1]),
            "alias": str(row[2]),
            "volume": int(row[3]),
            "title": str(row[4]),
            "count": int(row[5]),
            "is_full": bool(row[6]),
        }

    def next_sticker_pack_volume(self, kind: str, alias: str) -> int:
        row = self.db.execute(
            "SELECT COALESCE(MAX(volume), 0) FROM sticker_packs WHERE kind = ? AND alias = ?",
            (kind, alias),
        ).fetchone()
        return (int(row[0]) if row else 0) + 1

    def upsert_sticker_pack(
        self,
        short_name: str,
        *,
        kind: str,
        alias: str,
        volume: int,
        title: str,
        count: int = 0,
        is_full: bool = False,
    ) -> None:
        now = int(time.time())
        self.db.execute(
            "INSERT INTO sticker_packs(short_name, kind, alias, volume, title, count, is_full, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(short_name) DO UPDATE SET "
            "title = excluded.title, count = excluded.count, is_full = excluded.is_full, updated_at = excluded.updated_at",
            (short_name, kind, alias, int(volume), title, int(count), 1 if is_full else 0, now, now),
        )

    def mark_sticker_pack_full(self, short_name: str, *, count: int | None = None) -> None:
        now = int(time.time())
        if count is None:
            self.db.execute(
                "UPDATE sticker_packs SET is_full = 1, updated_at = ? WHERE short_name = ?",
                (now, short_name),
            )
        else:
            self.db.execute(
                "UPDATE sticker_packs SET is_full = 1, count = ?, updated_at = ? WHERE short_name = ?",
                (int(count), now, short_name),
            )

    def delete_sticker_pack(self, short_name: str) -> None:
        with self._tx():
            self.db.execute("DELETE FROM sticker_pack_items WHERE short_name = ?", (short_name,))
            self.db.execute("DELETE FROM sticker_packs WHERE short_name = ?", (short_name,))

    def add_sticker_pack_item(
        self,
        short_name: str,
        content_hash: str,
        *,
        file_id: str,
        file_unique_id: str = "",
        tg_doc_id: int = 0,
        sticker_format: str = "static",
        emoji: str = "😊",
        max_items: int = 120,
    ) -> int:
        now = int(time.time())
        with self._tx():
            cur = self.db.execute(
                "INSERT OR IGNORE INTO sticker_pack_items("
                "short_name, content_hash, file_id, file_unique_id, tg_doc_id, sticker_format, emoji, created_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    short_name,
                    content_hash,
                    file_id or content_hash,
                    file_unique_id,
                    int(tg_doc_id),
                    sticker_format,
                    emoji,
                    now,
                ),
            )
            inserted = max(0, cur.rowcount)
            cnt_row = self.db.execute(
                "SELECT count FROM sticker_packs WHERE short_name = ?",
                (short_name,),
            ).fetchone()
            base_count = int(cnt_row[0]) if cnt_row else 0
            new_count = base_count + inserted
            is_full = 1 if new_count >= int(max_items) else 0
            self.db.execute(
                "UPDATE sticker_packs SET count = ?, is_full = CASE WHEN is_full = 1 THEN 1 ELSE ? END, updated_at = ? "
                "WHERE short_name = ?",
                (new_count, is_full, now, short_name),
            )
            return new_count

    def list_sticker_packs(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT short_name, kind, alias, volume, title, count, is_full, updated_at "
            "FROM sticker_packs ORDER BY updated_at DESC, volume DESC"
        ).fetchall()
        return [
            {
                "short_name": str(r[0]),
                "kind": str(r[1]),
                "alias": str(r[2]),
                "volume": int(r[3]),
                "title": str(r[4]),
                "count": int(r[5]),
                "is_full": bool(r[6]),
                "updated_at": int(r[7]),
            }
            for r in rows
        ]

    # --- moment_notices (real-time Moments interaction notifications) -----
    @staticmethod
    def _moment_notice_row(row: tuple[Any, ...] | None) -> dict[str, Any] | None:
        if not row:
            return None
        return {
            "notice_id": str(row[0]),
            "moment_id": str(row[1]),
            "comment_id": str(row[2]),
            "tg_chat": int(row[3]),
            "tg_msg": int(row[4]),
            "tg_text": str(row[5]),
            "removed": bool(row[6]),
            "created_at": int(row[7]),
            "deleted": bool(row[8]),
        }

    def get_moment_notice(self, notice_id: str) -> dict[str, Any] | None:
        nid = str(notice_id or "").strip()
        if not nid:
            return None
        row = self.db.execute(
            "SELECT notice_id, moment_id, comment_id, tg_chat, tg_msg, tg_text, removed, created_at, deleted "
            "FROM moment_notices WHERE notice_id=?",
            (nid,),
        ).fetchone()
        return self._moment_notice_row(row)

    def find_moment_notice(
        self,
        *,
        notice_id: str = "",
        moment_id: str = "",
        comment_id: str = "",
    ) -> dict[str, Any] | None:
        if notice_id and (hit := self.get_moment_notice(notice_id)):
            return hit
        mid = str(moment_id or "").strip()
        cid = str(comment_id or "").strip()
        if mid and cid:
            row = self.db.execute(
                "SELECT notice_id, moment_id, comment_id, tg_chat, tg_msg, tg_text, removed, created_at, deleted "
                "FROM moment_notices WHERE moment_id=? AND comment_id=? ORDER BY rowid DESC LIMIT 1",
                (mid, cid),
            ).fetchone()
            return self._moment_notice_row(row)
        return None

    def save_moment_notice(
        self,
        notice_id: str,
        moment_id: str,
        comment_id: str,
        tg_chat: int,
        tg_msg: int,
        tg_text: str,
    ) -> None:
        self.db.execute(
            "INSERT INTO moment_notices("
            "notice_id, moment_id, comment_id, tg_chat, tg_msg, tg_text, removed, deleted, created_at"
            ") VALUES(?, ?, ?, ?, ?, ?, 0, 0, ?) "
            "ON CONFLICT(notice_id) DO UPDATE SET tg_chat=excluded.tg_chat, tg_msg=excluded.tg_msg, "
            "tg_text=excluded.tg_text, deleted=0",
            (
                str(notice_id).strip(),
                str(moment_id).strip(),
                str(comment_id or "").strip(),
                int(tg_chat),
                int(tg_msg),
                str(tg_text or ""),
                int(time.time()),
            ),
        )
        self._maybe_prune()

    def mark_moment_notice_removed(self, notice_id: str, tg_text: str | None = None) -> None:
        nid = str(notice_id or "").strip()
        if not nid:
            return
        if tg_text is not None:
            self.db.execute(
                "UPDATE moment_notices SET removed=1, tg_text=? WHERE notice_id=?",
                (str(tg_text), nid),
            )
        else:
            self.db.execute("UPDATE moment_notices SET removed=1 WHERE notice_id=?", (nid,))

    def mark_moment_notice_deleted(self, notice_id: str) -> None:
        nid = str(notice_id or "").strip()
        if not nid:
            return
        self.db.execute("UPDATE moment_notices SET deleted=1 WHERE notice_id=?", (nid,))

    def pending_moment_notices(self, *, max_age_seconds: int = 48 * 3600) -> list[dict[str, Any]]:
        cutoff = int(time.time()) - max(0, int(max_age_seconds))
        rows = self.db.execute(
            "SELECT notice_id, moment_id, comment_id, tg_chat, tg_msg, tg_text, removed, created_at, deleted "
            "FROM moment_notices WHERE deleted=0 AND created_at >= ? ORDER BY created_at ASC",
            (cutoff,),
        ).fetchall()
        return [rec for r in rows if (rec := self._moment_notice_row(r)) is not None]

    # --- payment cards (`paycard:*` in `kv`, schema-compatible with legacy bridge.db) ---
    @staticmethod
    def _parse_pay_card_row(key: str, raw_val: str | None) -> dict[str, Any] | None:
        if not raw_val:
            return None
        try:
            obj = json.loads(raw_val)
        except (TypeError, ValueError):
            return None
        if not isinstance(obj, dict):
            return None
        obj.setdefault("card_id", key[len("paycard:") :] if key.startswith("paycard:") else key)
        return obj

    def save_pay_card(self, record: dict[str, Any]) -> str:
        """Persist a bridged transfer / red-packet card record for passive in-place status updates."""
        card_id = str(record.get("card_id") or "").strip()
        if not card_id:
            basis = "|".join(
                str(record.get(k) or "").strip()
                for k in ("kind", "thread_id", "svr_id", "msg_uid", "tg_chat", "tg_msg_id")
            )
            card_id = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:20]
        rec = dict(record)
        rec["card_id"] = card_id
        rec.setdefault("created_at", time.time())
        rec["updated_at"] = time.time()
        self.set(f"paycard:{card_id}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
        self._maybe_prune()
        return card_id

    def get_pay_card(self, card_id: str) -> dict[str, Any] | None:
        cid = str(card_id or "").strip()
        if not cid:
            return None
        return self._parse_pay_card_row(f"paycard:{cid}", self.get(f"paycard:{cid}"))

    def update_pay_card(self, card_id: str, **updates: Any) -> dict[str, Any] | None:
        rec = self.get_pay_card(card_id)
        if rec is None:
            return None
        rec.update(updates)
        rec["updated_at"] = time.time()
        self.set(f"paycard:{rec['card_id']}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
        return rec

    def find_pay_card(
        self,
        *,
        thread_id: str = "",
        kind: str = "",
        svr_id: str = "",
        second_svr_id: str = "",
        msg_uid: str = "",
        send_id: str = "",
        transfer_id: str = "",
        is_sender: bool | None = None,
        allow_fallback: bool = True,
        recent_settled_sec: float = 0.0,
    ) -> dict[str, Any] | None:
        """Locate a tracked payment card by exact `svr_id`/`msg_uid` -> exact `send_id`/`transfer_id` -> thread fallback."""
        rows = self.db.execute(
            "SELECT key, value FROM kv WHERE key LIKE 'paycard:%' ORDER BY rowid DESC"
        ).fetchall()
        cards: list[dict[str, Any]] = []
        for k, v in rows:
            parsed = self._parse_pay_card_row(str(k), str(v))
            if parsed is not None:
                cards.append(parsed)
        if not cards:
            return None

        clean_tid = (thread_id or "").strip()
        clean_kind = (kind or "").strip().lower()
        clean_svr = (svr_id or "").strip()
        clean_svr2 = (second_svr_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_send_id = (send_id or "").strip()
        clean_tx_id = (transfer_id or "").strip()

        unsettled = frozenset({"", "pending", "pending_delayed", "unopened"})

        def _kind_ok(c: dict[str, Any]) -> bool:
            return not clean_kind or str(c.get("kind") or "").strip().lower() == clean_kind

        def _thread_ok(c: dict[str, Any]) -> bool:
            return not clean_tid or str(c.get("thread_id") or "").strip() == clean_tid

        # 1) Exact svr_id / msg_uid match
        target_svrs = {s for s in (clean_svr, clean_svr2) if s and s != "0"}
        if target_svrs or clean_uid:
            for c in cards:
                if not _kind_ok(c) or not _thread_ok(c):
                    continue
                c_svr = str(c.get("svr_id") or "").strip()
                c_uid = str(c.get("msg_uid") or "").strip()
                if (target_svrs and c_svr in target_svrs) or (clean_uid and c_uid == clean_uid):
                    return c

        # 2) Exact send_id (red packet) or transfer_id (transfer), preferring unsettled original card
        if clean_send_id or clean_tx_id:
            matched: list[dict[str, Any]] = []
            for c in cards:
                if not _kind_ok(c) or not _thread_ok(c):
                    continue
                if clean_send_id and str(c.get("send_id") or "").strip() == clean_send_id:
                    matched.append(c)
                elif clean_tx_id and str(c.get("transfer_id") or "").strip() == clean_tx_id:
                    matched.append(c)
            for c in matched:
                if str(c.get("status") or "").strip().lower() in unsettled:
                    return c
            if matched:
                return matched[0]
            if not allow_fallback:
                return None

        # 3) Fallback when notice carries no IDs: latest unsettled card in the same thread & kind
        if allow_fallback and clean_tid and clean_kind and not target_svrs and not clean_send_id and not clean_tx_id:
            for c in cards:
                if not _kind_ok(c) or not _thread_ok(c):
                    continue
                if str(c.get("status") or "").strip().lower() not in unsettled:
                    continue
                if is_sender is not None and bool(c.get("is_sender")) != bool(is_sender):
                    continue
                return c
            if recent_settled_sec > 0:
                cutoff = time.time() - float(recent_settled_sec)
                for c in cards:
                    if not _kind_ok(c) or not _thread_ok(c):
                        continue
                    if str(c.get("status") or "").strip().lower() in unsettled:
                        continue
                    if is_sender is not None and bool(c.get("is_sender")) != bool(is_sender):
                        continue
                    if float(c.get("updated_at") or 0.0) >= cutoff:
                        return c

        return None


