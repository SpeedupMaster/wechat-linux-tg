"""Durable SQLite event ring buffer, cursor cache, media index, and friend-request store."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PRUNE_BATCH_SIZE = 64
_MAINTENANCE_WRITE_INTERVAL = 256
_MAINTENANCE_TIME_INTERVAL_S = 300.0
_DEFAULT_MAX_MEDIA_INDEX = 50000
_DEFAULT_MAX_FRIEND_REQUESTS = 2000


class EventStore:
    """Thread-safe SQLite store backing `DBWatcher`'s durable event stream and indexes."""

    def __init__(
        self,
        event_db_path: Path,
        *,
        max_events: int = 20000,
        max_media_index: int = _DEFAULT_MAX_MEDIA_INDEX,
        max_friend_requests: int = _DEFAULT_MAX_FRIEND_REQUESTS,
    ) -> None:
        self.event_db_path = Path(event_db_path)
        self.max_events = max(100, int(max_events))
        self.max_media_index = max(100, int(max_media_index))
        self.max_friend_requests = max(100, int(max_friend_requests))
        self.lock = threading.RLock()
        self.conn = self._init_db(self.event_db_path)

        self._cursor_cache: dict[tuple[str, str], int] = {}
        self._emitted_svr_ids: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._last_event_id: int = 0
        self._emits_since_prune: int = 0
        self._writes_since_maintenance: int = 0
        self._last_maintenance_at: float = time.monotonic()

        self._warm_caches()

    @staticmethod
    def _init_db(path: Path) -> sqlite3.Connection:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA cache_size = -1024")
        conn.execute("PRAGMA journal_size_limit = 4194304")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                data_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS table_cursors (
                db_rel TEXT NOT NULL,
                table_name TEXT NOT NULL,
                last_local_id INTEGER NOT NULL,
                PRIMARY KEY (db_rel, table_name)
            );
            CREATE TABLE IF NOT EXISTS media_index (
                msg_uid TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                local_id INTEGER NOT NULL,
                msg_type TEXT NOT NULL,
                full_path TEXT,
                thumb_path TEXT,
                filename TEXT,
                mime TEXT,
                is_dat INTEGER NOT NULL DEFAULT 0,
                meta_json TEXT NOT NULL DEFAULT '{}',
                file_md5 TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS friend_requests (
                request_id TEXT PRIMARY KEY,
                dedup_key TEXT UNIQUE NOT NULL,
                wxid TEXT NOT NULL,
                create_time INTEGER NOT NULL,
                data_json TEXT NOT NULL
            );
            """
        )
        # Forward-compatible migration for existing events.db lacking `file_md5`
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_index)").fetchall()}
        if "file_md5" not in cols:
            conn.execute("ALTER TABLE media_index ADD COLUMN file_md5 TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_media_index_md5 ON media_index(file_md5)")
        conn.commit()
        return conn

    @staticmethod
    def _extract_message_svr_key(event_type: str, data: dict[str, Any]) -> tuple[str, str] | None:
        if event_type != "message.created":
            return None
        tid = str(data.get("thread_id") or "").strip()
        svr = str(data.get("svr_id") or "").strip()
        if not tid or not svr or svr == "0":
            return None
        return (tid, svr)

    def _remember_svr_key_unlocked(self, key: tuple[str, str]) -> None:
        self._emitted_svr_ids[key] = None
        self._emitted_svr_ids.move_to_end(key)
        while len(self._emitted_svr_ids) > self.max_events:
            self._emitted_svr_ids.popitem(last=False)

    def has_emitted_message_svr_id(self, thread_id: str, svr_id: str) -> bool:
        """Return True if a `message.created` event for `(thread_id, svr_id)` has already been emitted."""
        tid = (thread_id or "").strip()
        svr = (svr_id or "").strip()
        if not tid or not svr or svr == "0":
            return False
        with self.lock:
            return (tid, svr) in self._emitted_svr_ids

    def _warm_caches(self) -> None:
        with self.lock:
            row = self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()
            self._last_event_id = int(row[0]) if row else 0
            cursor_rows = self.conn.execute(
                "SELECT db_rel, table_name, last_local_id FROM table_cursors"
            ).fetchall()
            self._cursor_cache = {
                (str(db_rel), str(tname)): int(lid)
                for db_rel, tname, lid in cursor_rows
            }
            self._emitted_svr_ids.clear()
            try:
                cur = self.conn.execute(
                    "SELECT json_extract(data_json, '$.thread_id'), json_extract(data_json, '$.svr_id') "
                    "FROM events WHERE type = 'message.created' AND json_valid(data_json) ORDER BY id ASC"
                )
                try:
                    for raw_tid, raw_svr in cur:
                        tid = str(raw_tid or "").strip()
                        svr = str(raw_svr or "").strip()
                        if tid and svr and svr != "0":
                            self._remember_svr_key_unlocked((tid, svr))
                finally:
                    cur.close()
            except sqlite3.OperationalError:
                cur = self.conn.execute(
                    "SELECT data_json FROM events WHERE type = 'message.created' ORDER BY id ASC"
                )
                try:
                    for (raw_json,) in cur:
                        try:
                            parsed = json.loads(raw_json)
                        except ValueError:
                            continue
                        if isinstance(parsed, dict):
                            svr_key = self._extract_message_svr_key("message.created", parsed)
                            if svr_key is not None:
                                self._remember_svr_key_unlocked(svr_key)
                finally:
                    cur.close()

    def shrink_memory(self) -> None:
        with self.lock:
            try:
                self.conn.execute("PRAGMA shrink_memory")
            except Exception:
                pass

    def close(self) -> None:
        with self.lock:
            try:
                self.conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Events ring buffer (O(1) batched pruning)
    # ------------------------------------------------------------------

    def insert_event(self, event_type: str, data: dict[str, Any]) -> int:
        ts = int(time.time())
        payload_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        svr_key = self._extract_message_svr_key(event_type, data)
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO events(type, timestamp, data_json) VALUES (?, ?, ?)",
                (event_type, ts, payload_json),
            )
            event_id = int(cur.lastrowid or 0)
            if event_id > self._last_event_id:
                self._last_event_id = event_id
            if svr_key is not None:
                self._remember_svr_key_unlocked(svr_key)
            self._emits_since_prune += 1
            self._writes_since_maintenance += 1

            # O(1) primary-key range delete batched every 64 events (avoids SELECT COUNT(*) per emit)
            if self._emits_since_prune >= _PRUNE_BATCH_SIZE:
                cutoff = event_id - self.max_events
                if cutoff > 0:
                    self.conn.execute("DELETE FROM events WHERE id <= ?", (cutoff,))
                self._emits_since_prune = 0
            self.conn.commit()
        return event_id

    def get_events_after(self, after_id: int, limit: int = 200) -> list[dict[str, Any]]:
        with self.lock:
            min_id = max(0, self._last_event_id - self.max_events)
            effective_after = max(int(after_id), min_id)
            rows = self.conn.execute(
                "SELECT id, type, timestamp, data_json FROM events WHERE id > ? ORDER BY id ASC LIMIT ?",
                (effective_after, max(1, int(limit))),
            ).fetchall()
        events: list[dict[str, Any]] = []
        for row_id, ev_type, ts, data_json in rows:
            events.append(
                {
                    "id": int(row_id),
                    "type": str(ev_type),
                    "timestamp": int(ts),
                    "data": json.loads(data_json),
                }
            )
        return events

    # ------------------------------------------------------------------
    # Table cursors (in-memory cached)
    # ------------------------------------------------------------------

    def get_cursor(self, db_rel: str, table_name: str) -> int | None:
        key = (db_rel, table_name)
        with self.lock:
            cached = self._cursor_cache.get(key)
            if cached is not None:
                return cached
            row = self.conn.execute(
                "SELECT last_local_id FROM table_cursors WHERE db_rel = ? AND table_name = ?",
                (db_rel, table_name),
            ).fetchone()
            if row is None:
                return None
            val = int(row[0])
            self._cursor_cache[key] = val
            return val

    def set_cursor(self, db_rel: str, table_name: str, last_local_id: int) -> None:
        val = int(last_local_id)
        key = (db_rel, table_name)
        with self.lock:
            if self._cursor_cache.get(key) == val:
                return
            self.conn.execute(
                """
                INSERT INTO table_cursors(db_rel, table_name, last_local_id)
                VALUES (?, ?, ?)
                ON CONFLICT(db_rel, table_name) DO UPDATE SET last_local_id = excluded.last_local_id
                """,
                (db_rel, table_name, val),
            )
            self.conn.commit()
            self._cursor_cache[key] = val

    # ------------------------------------------------------------------
    # Media index (with indexed `file_md5`)
    # ------------------------------------------------------------------

    def record_media_index(
        self,
        data: dict[str, Any],
        full_path: Path | None,
        thumb_path: Path | None,
        *,
        is_dat: int,
    ) -> None:
        media = data.get("media") or {}
        file_md5 = str(media.get("md5") or "").strip().lower()
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO media_index(
                    msg_uid, thread_id, local_id, msg_type,
                    full_path, thumb_path, filename, mime, is_dat, meta_json, file_md5
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(msg_uid) DO UPDATE SET
                    full_path = excluded.full_path,
                    thumb_path = excluded.thumb_path,
                    filename = excluded.filename,
                    mime = excluded.mime,
                    is_dat = excluded.is_dat,
                    meta_json = excluded.meta_json,
                    file_md5 = excluded.file_md5
                """,
                (
                    data["msg_uid"],
                    data["thread_id"],
                    int(data["local_id"]),
                    str(data["msg_type"]),
                    str(full_path) if full_path is not None else None,
                    str(thumb_path) if thumb_path is not None else None,
                    str(media.get("filename") or ""),
                    str(media.get("mime") or "application/octet-stream"),
                    int(is_dat),
                    json.dumps(media, ensure_ascii=False),
                    file_md5,
                ),
            )
            self._writes_since_maintenance += 1
            self.conn.commit()

    def get_media_index_row(self, msg_uid: str) -> tuple[Any, ...] | None:
        with self.lock:
            return self.conn.execute(
                """
                SELECT thread_id, local_id, msg_type, full_path, thumb_path,
                       filename, mime, is_dat, meta_json
                FROM media_index WHERE msg_uid = ?
                """,
                (msg_uid,),
            ).fetchone()

    def lookup_media_by_md5(self, md5: str, *, limit: int = 5) -> list[tuple[str | None, str | None]]:
        clean = (md5 or "").strip().lower()
        if not clean:
            return []
        cap = max(1, int(limit))
        with self.lock:
            rows = self.conn.execute(
                "SELECT full_path, thumb_path FROM media_index WHERE file_md5 = ? LIMIT ?",
                (clean, cap),
            ).fetchall()
            if rows:
                return [(r[0], r[1]) for r in rows]
            # Legacy fallback only for rows written before `file_md5` was populated
            legacy_rows = self.conn.execute(
                "SELECT full_path, thumb_path FROM media_index WHERE file_md5 = '' AND lower(meta_json) LIKE ? LIMIT ?",
                (f"%{clean}%", cap),
            ).fetchall()
            return [(r[0], r[1]) for r in legacy_rows]

    # ------------------------------------------------------------------
    # Friend requests
    # ------------------------------------------------------------------

    def record_friend_request(self, data: dict[str, Any]) -> bool:
        req_id = str(data.get("request_id") or "").strip()
        dedup_key = str(data.get("dedup_key") or req_id).strip()
        wxid = str(data.get("wxid") or "").strip()
        if not req_id or not wxid:
            return False
        create_time = int(data.get("create_time") or int(time.time()))
        payload_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with self.lock:
            existing = self.conn.execute(
                "SELECT 1 FROM friend_requests WHERE request_id = ? OR dedup_key = ? LIMIT 1",
                (req_id, dedup_key),
            ).fetchone()
            if existing is not None:
                return False
            self.conn.execute(
                """
                INSERT INTO friend_requests(request_id, dedup_key, wxid, create_time, data_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (req_id, dedup_key, wxid, create_time, payload_json),
            )
            self._writes_since_maintenance += 1
            self.conn.commit()
        return True

    def get_friend_request(self, request_id: str) -> dict[str, Any] | None:
        clean_id = (request_id or "").strip()
        if not clean_id:
            return None
        with self.lock:
            row = self.conn.execute(
                "SELECT data_json FROM friend_requests WHERE request_id = ? LIMIT 1",
                (clean_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            parsed = json.loads(row[0])
            return dict(parsed) if isinstance(parsed, dict) else None
        except ValueError:
            return None

    def list_friend_requests(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent stored friend requests newest-first."""
        cap = max(1, min(int(limit or 100), 500))
        with self.lock:
            rows = self.conn.execute(
                "SELECT data_json FROM friend_requests ORDER BY create_time DESC, rowid DESC LIMIT ?",
                (cap,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for (raw_json,) in rows:
            try:
                parsed = json.loads(raw_json)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                out.append(dict(parsed))
        return out

    # ------------------------------------------------------------------
    # Periodic maintenance & account reset
    # ------------------------------------------------------------------

    def run_maintenance(self, *, force: bool = False) -> bool:
        """Prune `events`, `media_index`, and `friend_requests` bounds and run passive WAL checkpoint."""
        now = time.monotonic()
        if (
            not force
            and self._writes_since_maintenance < _MAINTENANCE_WRITE_INTERVAL
            and (now - self._last_maintenance_at) < _MAINTENANCE_TIME_INTERVAL_S
        ):
            return False

        with self.lock:
            # 1. Bound events
            cutoff = self._last_event_id - self.max_events
            if cutoff > 0:
                self.conn.execute("DELETE FROM events WHERE id <= ?", (cutoff,))
            self._emits_since_prune = 0

            # 2. Bound media_index (keep latest max_media_index rows by rowid)
            row = self.conn.execute("SELECT MAX(rowid) FROM media_index").fetchone()
            max_media_rid = int(row[0]) if (row and row[0] is not None) else 0
            if max_media_rid > self.max_media_index:
                self.conn.execute(
                    """
                    DELETE FROM media_index WHERE rowid NOT IN (
                        SELECT rowid FROM media_index ORDER BY rowid DESC LIMIT ?
                    )
                    """,
                    (self.max_media_index,),
                )

            # 3. Bound friend_requests (keep latest max_friend_requests rows by rowid)
            fr_row = self.conn.execute("SELECT MAX(rowid) FROM friend_requests").fetchone()
            max_fr_rid = int(fr_row[0]) if (fr_row and fr_row[0] is not None) else 0
            if max_fr_rid > self.max_friend_requests:
                self.conn.execute(
                    """
                    DELETE FROM friend_requests WHERE rowid NOT IN (
                        SELECT rowid FROM friend_requests ORDER BY rowid DESC LIMIT ?
                    )
                    """,
                    (self.max_friend_requests,),
                )

            self.conn.commit()
            try:
                self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error as exc:
                logger.debug("Passive WAL checkpoint skipped on events.db: %s", exc)

            self._writes_since_maintenance = 0
            self._last_maintenance_at = now
        return True

    def reset_account_state(self) -> None:
        """Clear per-account cursors and media_index when switching WeChat accounts."""
        with self.lock:
            self._cursor_cache.clear()
            self._emitted_svr_ids.clear()
            self.conn.execute("DELETE FROM media_index")
            self.conn.execute("DELETE FROM table_cursors")
            self.conn.commit()
