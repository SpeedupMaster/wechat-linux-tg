"""WAL/inotify DBWatcher, first-login flood guard, media landing backoff, and event ring buffer.

Responsibilities:
- Watch WeChat 4.x WCDB `.db-wal` / directory changes via Linux `inotify` (`ctypes` `libc`)
  with automatic cross-platform mtime/poll fallback on Windows/macOS.
- First-login flood guard (Settled Decision #4): initialize unseen `Msg_<md5>` tables to
  `MAX(local_id)` by default so historical sync never floods Telegram.
- Media landing short backoff (Settled Decision #2): non-blocking async retries waiting for
  newly arrived media files to land on disk before emitting `message.created`.
- Durable SQLite ring buffer (default 20,000 events) in `event_db_path`.
- Contact target disambiguation, group member lookup, avatar fetch, media resolution, and
  outbound `is_sender=1` confirmation for `ui_queue.py` and `server.py`.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import logging
import mimetypes
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from wechat_box.dat_decrypt import V4_MAGIC_V1, V4_MAGIC_V2, detect_media_mime
from wechat_box.parser import (
    extract_protobuf_strings,
    extract_voice_transcript,
    parse_friend_request_xml,
    parse_wcdb_message,
)
from wechat_box.sns import SnsError, SnsManager, tid_to_u64, u64_to_signed64
from wechat_box.sqlcipher_pool import SQLCipherPool, decompress_wcdb_field

logger = logging.getLogger(__name__)

_IN_NONBLOCK = 0x800
_IN_CLOEXEC = 0x80000
_IN_MODIFY = 0x00000002
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_WATCH_MASK = _IN_MODIFY | _IN_CLOSE_WRITE | _IN_MOVED_TO | _IN_CREATE

_MEDIA_MSG_TYPES = frozenset({"image", "voice", "video", "file", "sticker"})


class _LinuxInotifyWatcher:
    """Thin ctypes wrapper around Linux `inotify_init1`/`inotify_add_watch`."""

    def __init__(self, loop: asyncio.AbstractEventLoop, on_change: Callable[[], None]) -> None:
        self._loop = loop
        self._on_change = on_change
        self._libc: ctypes.CDLL | None = None
        self._fd: int = -1
        self._watched_dirs: set[Path] = set()

    def start(self, root_dir: Path) -> bool:
        if sys.platform != "linux":
            return False
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            fd = int(libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC))
            if fd < 0:
                return False
            self._libc = libc
            self._fd = fd
            self.add_directory_tree(root_dir)
            self._loop.add_reader(self._fd, self._handle_readable)
            return True
        except Exception as exc:
            logger.debug("Linux inotify unavailable (%s); falling back to polling", exc)
            self.close()
            return False

    def add_directory_tree(self, root_dir: Path) -> None:
        if self._fd < 0 or self._libc is None or not root_dir.exists():
            return
        candidates = [root_dir]
        for child in root_dir.rglob("*"):
            if child.is_dir():
                candidates.append(child)
        for directory in candidates:
            if directory in self._watched_dirs:
                continue
            wd = int(self._libc.inotify_add_watch(self._fd, os.fsencode(directory), _IN_WATCH_MASK))
            if wd >= 0:
                self._watched_dirs.add(directory)

    def _handle_readable(self) -> None:
        if self._fd < 0:
            return
        changed = False
        while True:
            try:
                data = os.read(self._fd, 4096)
                if not data:
                    break
                changed = True
            except BlockingIOError:
                break
            except OSError:
                break
        if changed:
            self._on_change()

    def close(self) -> None:
        if self._fd >= 0:
            try:
                self._loop.remove_reader(self._fd)
            except Exception:
                pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1
        self._watched_dirs.clear()


class DBWatcher:
    """Watches WeChat 4.x WCDB databases, emits durable events, and serves read queries."""

    def __init__(
        self,
        pool: SQLCipherPool,
        event_db_path: Path,
        *,
        media_root: Path | None = None,
        poll_interval: float = 0.25,
        media_wait_timeout: float = 3.0,
        max_events: int = 20000,
        bootstrap_from_zero: bool = False,
        dat_xor_key: int | None = None,
        dat_aes_key: bytes | None = None,
        ensure_dat_aes_key_fn: Callable[[], bytes | None] | None = None,
        self_wxid: str = "",
        self_nickname: str = "",
    ) -> None:
        self.pool = pool
        self.event_db_path = Path(event_db_path)
        self.media_root = Path(media_root) if media_root is not None else pool.db_storage_dir.parent
        self.poll_interval = max(0.05, float(poll_interval))
        self.media_wait_timeout = max(0.0, float(media_wait_timeout))
        self.max_events = max(100, int(max_events))
        self.bootstrap_from_zero = bool(bootstrap_from_zero)
        self.dat_xor_key = dat_xor_key
        self.dat_aes_key = dat_aes_key
        self.ensure_dat_aes_key_fn = ensure_dat_aes_key_fn
        self._last_dat_aes_probe_at: float = 0.0

        self.is_ready: bool = False
        self.self_wxid: str = self_wxid
        self.self_nickname: str = self_nickname

        self._db_lock = threading.RLock()
        self._event_conn = self._init_event_db(self.event_db_path)

        self._contacts_cache: dict[str, dict[str, Any]] = {}
        self._contacts_loaded_at: float = 0.0
        self._contacts_initial_synced: bool = False
        self._emoticon_cache: dict[str, dict[str, str]] = {}
        self._emoticon_loaded_at: float = 0.0
        self._name2id_cache: dict[str, dict[str, str]] = {}
        self._tail_row_states: dict[tuple[str, str], dict[int, tuple[str, str, str]]] = {}
        self._session_unreads: dict[str, int] = {}
        self._session_timestamps: dict[str, int] = {}
        self._session_mutes: dict[str, bool] = {}
        self._session_initial_synced: bool = False

        self._running = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._pending_media_tasks: set[asyncio.Task[None]] = set()
        self._event_waiters: list[asyncio.Event] = []
        self._wal_waiters: list[asyncio.Event] = []
        self._inotify: _LinuxInotifyWatcher | None = None
        self._last_fs_sig: dict[str, tuple[int, int]] = {}
        self.sns = SnsManager(
            self.pool,
            staging_dir=self.event_db_path.parent / "sns",
            self_wxid_fn=lambda: self.self_wxid,
            contact_name_fn=self._resolve_sender_name,
        )

    @staticmethod
    def _init_event_db(path: Path) -> sqlite3.Connection:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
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
                meta_json TEXT NOT NULL DEFAULT '{}'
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
        conn.commit()
        return conn

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start background WAL watcher loop (Linux inotify + polling fallback)."""
        if self._running:
            return
        self._running = True
        self._loop = asyncio.get_running_loop()

        self._inotify = _LinuxInotifyWatcher(self._loop, self._notify_wal_change)
        if not self._inotify.start(self.pool.db_storage_dir):
            self._inotify = None

        await self.poll_once()
        self._watch_task = asyncio.create_task(self._watch_loop(), name="db-watcher-loop")

    async def stop(self) -> None:
        """Stop watcher loop, wait/cancel pending media tasks, and close event DB."""
        self._running = False
        if self._inotify is not None:
            self._inotify.close()
            self._inotify = None
        if self._watch_task is not None:
            self._watch_task.cancel()
            try:
                await self._watch_task
            except asyncio.CancelledError:
                pass
            self._watch_task = None

        for task in list(self._pending_media_tasks):
            task.cancel()
        if self._pending_media_tasks:
            await asyncio.gather(*self._pending_media_tasks, return_exceptions=True)
            self._pending_media_tasks.clear()

        self._notify_event_waiters()
        self._notify_wal_change()

        await self.sns.close()

        with self._db_lock:
            try:
                self._event_conn.close()
            except Exception:
                pass

    def _notify_event_waiters(self) -> None:
        for waiter in list(self._event_waiters):
            waiter.set()

    def _notify_wal_change(self) -> None:
        for waiter in list(self._wal_waiters):
            waiter.set()

    async def _watch_loop(self) -> None:
        while self._running:
            waiter = asyncio.Event()
            self._wal_waiters.append(waiter)
            try:
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=self.poll_interval)
                except TimeoutError:
                    pass
                if not self._running:
                    break
                if self._inotify is not None:
                    self._inotify.add_directory_tree(self.pool.db_storage_dir)
                if self._detect_fs_changes() or not self.is_ready:
                    self._notify_wal_change()
                    await self.poll_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error inside DBWatcher loop")
            finally:
                try:
                    self._wal_waiters.remove(waiter)
                except ValueError:
                    pass

    def _detect_fs_changes(self) -> bool:
        sig: dict[str, tuple[int, int]] = {}
        root = self.pool.db_storage_dir
        if root.exists():
            for path in root.rglob("*.db*"):
                if path.is_file():
                    try:
                        st = path.stat()
                        sig[path.relative_to(root).as_posix()] = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        continue
        if sig != self._last_fs_sig:
            self._last_fs_sig = sig
            return True
        return False

    # ------------------------------------------------------------------
    # Ring-buffer event store
    # ------------------------------------------------------------------

    def emit_event(self, event_type: str, data: dict[str, Any]) -> int:
        """Persist an event into the SQLite ring buffer and wake SSE waiters."""
        ts = int(time.time())
        payload_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with self._db_lock:
            cur = self._event_conn.execute(
                "INSERT INTO events(type, timestamp, data_json) VALUES (?, ?, ?)",
                (event_type, ts, payload_json),
            )
            event_id = int(cur.lastrowid or 0)
            # Prune ring buffer if above max_events
            count = int(self._event_conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
            if count > self.max_events:
                excess = count - self.max_events
                self._event_conn.execute(
                    "DELETE FROM events WHERE id IN (SELECT id FROM events ORDER BY id ASC LIMIT ?)",
                    (excess,),
                )
            self._event_conn.commit()

        if self._loop is not None and not self._loop.is_closed():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is self._loop:
                self._notify_event_waiters()
            else:
                self._loop.call_soon_threadsafe(self._notify_event_waiters)
        else:
            self._notify_event_waiters()

        return event_id

    def get_events_after(self, after_id: int, limit: int = 200) -> list[dict[str, Any]]:
        """Read persisted events with `id > after_id` ordered ascending."""
        with self._db_lock:
            rows = self._event_conn.execute(
                "SELECT id, type, timestamp, data_json FROM events WHERE id > ? ORDER BY id ASC LIMIT ?",
                (int(after_id), max(1, int(limit))),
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

    async def wait_for_events(self, after_id: int, timeout: float = 15.0) -> list[dict[str, Any]]:
        """Return events after `after_id` immediately if present, else wait up to `timeout`s."""
        immediate = self.get_events_after(after_id)
        if immediate:
            return immediate

        self._loop = asyncio.get_running_loop()
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            waiter = asyncio.Event()
            self._event_waiters.append(waiter)
            try:
                # Re-check after registering waiter to avoid race
                batch = self.get_events_after(after_id)
                if batch:
                    return batch
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=remaining)
                except TimeoutError:
                    return self.get_events_after(after_id)
            finally:
                try:
                    self._event_waiters.remove(waiter)
                except ValueError:
                    pass

    # ------------------------------------------------------------------
    # Message polling, flood guard & media backoff
    # ------------------------------------------------------------------

    def _get_cursor(self, db_rel: str, table_name: str) -> int | None:
        with self._db_lock:
            row = self._event_conn.execute(
                "SELECT last_local_id FROM table_cursors WHERE db_rel = ? AND table_name = ?",
                (db_rel, table_name),
            ).fetchone()
            return int(row[0]) if row is not None else None

    def _set_cursor(self, db_rel: str, table_name: str, last_local_id: int) -> None:
        with self._db_lock:
            self._event_conn.execute(
                """
                INSERT INTO table_cursors(db_rel, table_name, last_local_id)
                VALUES (?, ?, ?)
                ON CONFLICT(db_rel, table_name) DO UPDATE SET last_local_id = excluded.last_local_id
                """,
                (db_rel, table_name, int(last_local_id)),
            )
            self._event_conn.commit()

    def _list_message_dbs(self) -> list[str]:
        dbs = self.pool.list_databases()
        msg_dbs = [
            db for db in dbs
            if "message" in db.lower() and not db.lower().endswith("fts.db") and "resource" not in db.lower()
        ]
        return msg_dbs

    def _find_contact_db(self) -> str | None:
        dbs = self.pool.list_databases()
        for db in dbs:
            if Path(db).name.lower() == "contact.db":
                return db
        for db in dbs:
            name = Path(db).name.lower()
            if "contact" in name and "openim" not in name:
                return db
        return None

    def _find_openim_contact_db(self) -> str | None:
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if name in ("openim_contact.db", "openim.db") or "openim" in name:
                return db
        return None

    def _find_emoticon_db(self) -> str | None:
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if name in ("emoticon.db", "emotion.db") or "emoticon" in name or "emotion" in name:
                return db
        return None

    def _find_head_image_db(self) -> str | None:
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if "head_image" in name or "avatar" in name:
                return db
        return None

    def _find_session_db(self) -> str | None:
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if name == "session.db":
                return db
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if "session" in name and not name.endswith("fts.db"):
                return db
        return None

    def _read_session_rows(self) -> tuple[dict[str, dict[str, Any]], bool]:
        """Read `SessionTable` / `session` rows from `session.db`, updating `self._session_mutes`."""
        sess_db = self._find_session_db()
        if not sess_db:
            return {}, False
        try:
            tables = [
                str(r["name"])
                for r in self.pool.query(sess_db, "SELECT name FROM sqlite_master WHERE type='table'")
                if r.get("name")
            ]
        except Exception as exc:
            logger.debug("Skipping unreadable session DB %s: %s", sess_db, exc)
            return {}, False

        target_table = ""
        for cand in ("SessionTable", "session", "Session"):
            if cand in tables:
                target_table = cand
                break
        if not target_table:
            target_table = next((t for t in tables if "session" in t.lower()), "")
        if not target_table:
            return {}, False

        try:
            rows = self.pool.query(sess_db, f'SELECT * FROM "{target_table}"')
        except Exception as exc:
            logger.debug("Failed reading %s.%s: %s", sess_db, target_table, exc)
            return {}, False

        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            wxid = str(
                row.get("username")
                or row.get("usrName")
                or row.get("strUsrName")
                or row.get("wxid")
                or ""
            ).strip()
            if not wxid:
                continue
            unread_raw = row.get(
                "unread_count",
                row.get("unreadCount", row.get("unReadCount", 0)),
            )
            try:
                unread = max(0, int(unread_raw or 0))
            except (TypeError, ValueError):
                unread = 0
            ts_raw = row.get(
                "last_timestamp",
                row.get("sort_timestamp", row.get("timestamp", 0)),
            )
            try:
                last_ts = max(0, int(ts_raw or 0))
            except (TypeError, ValueError):
                last_ts = 0

            mute_col_val = row.get("is_mute", row.get("is_muted", row.get("mute_flag", row.get("muted"))))
            is_mute: bool | None = None
            if mute_col_val is not None:
                try:
                    is_mute = bool(int(mute_col_val))
                except (TypeError, ValueError):
                    is_mute = bool(mute_col_val)
                self._session_mutes[wxid] = is_mute

            out[wxid] = {
                "unread_count": unread,
                "last_timestamp": last_ts,
                "is_mute": is_mute,
            }
        return out, True

    def _refresh_emoticon_cache_if_needed(self, *, force: bool = False) -> None:
        if not force and self._emoticon_cache and (time.monotonic() - self._emoticon_loaded_at) < 10.0:
            return
        emo_db = self._find_emoticon_db()
        if not emo_db:
            return
        try:
            tables = [
                str(r["name"])
                for r in self.pool.query(emo_db, "SELECT name FROM sqlite_master WHERE type='table'")
                if r.get("name")
            ]
        except Exception as exc:
            logger.debug("Emoticon DB table list failed on %s: %s", emo_db, exc)
            return

        cache: dict[str, dict[str, str]] = {}
        for tname in tables:
            tlow = tname.lower()
            if "emoticon" not in tlow and "emotion" not in tlow and "emoji" not in tlow:
                continue
            try:
                rows = self.pool.query(emo_db, f'SELECT * FROM "{tname}"')
            except Exception:
                continue
            for row in rows:
                md5 = str(row.get("md5") or row.get("MD5") or "").strip().lower()
                if not md5:
                    continue
                cdn_url = str(
                    row.get("cdn_url")
                    or row.get("cdnUrl")
                    or row.get("extern_url")
                    or row.get("externUrl")
                    or ""
                ).strip()
                thumb_url = str(row.get("thumb_url") or row.get("thumbUrl") or "").strip()
                encrypt_url = str(row.get("encrypt_url") or row.get("encryptUrl") or "").strip()
                aes_key = str(row.get("aes_key") or row.get("aesKey") or "").strip()
                if cdn_url or thumb_url or encrypt_url:
                    prev = cache.get(md5, {})
                    cache[md5] = {
                        "cdn_url": cdn_url or prev.get("cdn_url", ""),
                        "thumb_url": thumb_url or prev.get("thumb_url", ""),
                        "encrypt_url": encrypt_url or prev.get("encrypt_url", ""),
                        "aes_key": aes_key or prev.get("aes_key", ""),
                    }
        self._emoticon_cache = cache
        self._emoticon_loaded_at = time.monotonic()

    def lookup_emoticon(self, md5: str) -> dict[str, str] | None:
        """Look up sticker CDN/thumb URL metadata by MD5 from `emoticon.db`."""
        clean_md5 = (md5 or "").strip().lower()
        if not clean_md5:
            return None
        self._refresh_emoticon_cache_if_needed(force=False)
        hit = self._emoticon_cache.get(clean_md5)
        if hit is None and (time.monotonic() - self._emoticon_loaded_at) >= 2.0:
            self._refresh_emoticon_cache_if_needed(force=True)
            hit = self._emoticon_cache.get(clean_md5)
        return hit

    def _enrich_sticker_cdn_meta(self, data: dict[str, Any], media_hints: dict[str, Any]) -> None:
        if data.get("msg_type") != "sticker":
            return
        media = data.get("media")
        if not isinstance(media, dict):
            return
        md5 = str(media.get("md5") or media_hints.get("md5") or "").strip().lower()
        if not md5:
            return
        emo = self.lookup_emoticon(md5)
        if not emo:
            return
        cand_url = emo.get("cdn_url") or emo.get("thumb_url") or ""
        if cand_url.startswith(("http://", "https://")) and not media.get("cdn_url"):
            media["cdn_url"] = cand_url
            media_hints.setdefault("cdn_url", cand_url)
        if emo.get("thumb_url") and not media.get("thumb_url"):
            media["thumb_url"] = emo["thumb_url"]
        if emo.get("encrypt_url") and not media.get("encrypt_url"):
            media["encrypt_url"] = emo["encrypt_url"]
        if emo.get("aes_key") and not media.get("aes_key"):
            media["aes_key"] = emo["aes_key"]

    def _load_name2id_map(self, db_rel: str) -> dict[str, str]:
        """Map `Msg_<md5(user_name)>` (lowercase) -> `user_name` for a message DB."""
        md5_to_user: dict[str, str] = {}
        try:
            tables = {
                r["name"]
                for r in self.pool.query(
                    db_rel, "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "Name2Id" in tables:
                rows = self.pool.query(db_rel, "SELECT rowid, user_name FROM Name2Id")
                for row in rows:
                    uname = str(row.get("user_name") or "").strip()
                    if uname:
                        digest = hashlib.md5(uname.encode("utf-8")).hexdigest().lower()
                        md5_to_user[f"msg_{digest}"] = uname
                        if row.get("rowid") is not None:
                            md5_to_user[f"id:{row['rowid']}"] = uname
        except Exception as exc:
            logger.debug("Name2Id lookup skipped on %s: %s", db_rel, exc)

        # Supplement from contacts cache so even DBs without Name2Id resolve thread_id
        for wxid in self._contacts_cache:
            digest = hashlib.md5(wxid.encode("utf-8")).hexdigest().lower()
            md5_to_user.setdefault(f"msg_{digest}", wxid)

        self._name2id_cache[db_rel] = md5_to_user
        return md5_to_user

    def _table_columns(self, db_rel: str, table_name: str) -> set[str]:
        rows = self.pool.query(db_rel, f'PRAGMA table_info("{table_name}")')
        return {str(r["name"]) for r in rows}

    def _resolve_sender_name(self, wxid: str) -> str:
        if not wxid:
            return ""
        if wxid == self.self_wxid and self.self_nickname:
            return self.self_nickname
        contact = self._contacts_cache.get(wxid)
        if contact:
            return contact.get("remark") or contact.get("nickname") or wxid
        return wxid

    def _record_tail_state(
        self,
        db_rel: str,
        table_name: str,
        local_id: int,
        event_type: str,
        msg_type: str,
        svr_id: str,
    ) -> None:
        state_map = self._tail_row_states.setdefault((db_rel, table_name), {})
        state_map[int(local_id)] = (event_type, msg_type, svr_id)
        if len(state_map) > 48:
            for old_lid in sorted(state_map)[: len(state_map) - 32]:
                state_map.pop(old_lid, None)

    def _seed_tail_window(
        self,
        db_rel: str,
        table_name: str,
        thread_id: str,
        name_map: dict[str, str],
    ) -> None:
        try:
            tail_rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" ORDER BY local_id DESC LIMIT 16',
            )
        except Exception:
            return
        for raw_row in reversed(tail_rows):
            lid = int(raw_row.get("local_id", 0))
            if lid <= 0:
                continue
            effective_thread = str(raw_row.get("thread_id") or "") or thread_id or table_name
            enriched = dict(raw_row)
            if not enriched.get("sender_id") and enriched.get("real_sender_id") is not None:
                mapped = name_map.get(f"id:{enriched['real_sender_id']}", "")
                if mapped:
                    enriched["sender_id"] = mapped
            parsed = parse_wcdb_message(
                enriched,
                effective_thread,
                self_wxid=self.self_wxid,
                sender_name_resolver=self._resolve_sender_name,
            )
            dt = parsed["data"]
            self._record_tail_state(
                db_rel,
                table_name,
                lid,
                str(parsed["event_type"]),
                str(dt.get("msg_type") or ""),
                str(dt.get("svr_id") or ""),
            )

    def _check_tail_mutations(
        self,
        db_rel: str,
        table_name: str,
        cursor: int,
        thread_id: str,
        name_map: dict[str, str],
    ) -> int:
        """Detect in-place WCDB row updates (`49/74 -> 49/6` file completion & in-place recall)."""
        state_map = self._tail_row_states.get((db_rel, table_name))
        if not state_map or cursor <= 0:
            return 0
        try:
            tail_rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id <= ? ORDER BY local_id DESC LIMIT 16',
                (int(cursor),),
            )
        except Exception:
            return 0

        emitted = 0
        for raw_row in reversed(tail_rows):
            lid = int(raw_row.get("local_id", 0))
            prev = state_map.get(lid)
            if prev is None:
                continue
            prev_ev, prev_mtype, prev_svr = prev
            raw_type = int(raw_row.get("local_type", raw_row.get("type", raw_row.get("Type", 0))) or 0)
            base_type = raw_type & 0xFFFFFFFF

            check_file_upgrade = prev_mtype == "file_pending" and base_type == 49
            check_inplace_revoke = (
                base_type in (10000, 10002)
                and prev_ev != "message.revoked"
                and prev_mtype not in ("system", "pat")
            )
            if not (check_file_upgrade or check_inplace_revoke):
                continue

            effective_thread = str(raw_row.get("thread_id") or "") or thread_id or table_name
            enriched = dict(raw_row)
            if not enriched.get("sender_id") and enriched.get("real_sender_id") is not None:
                mapped = name_map.get(f"id:{enriched['real_sender_id']}", "")
                if mapped:
                    enriched["sender_id"] = mapped
            parsed = parse_wcdb_message(
                enriched,
                effective_thread,
                self_wxid=self.self_wxid,
                sender_name_resolver=self._resolve_sender_name,
            )
            ev_type = str(parsed["event_type"])
            dt = parsed["data"]
            m_hints = parsed["media_hints"]

            if check_file_upgrade and ev_type == "message.created" and dt.get("msg_type") == "file":
                self._record_tail_state(db_rel, table_name, lid, ev_type, "file", str(dt.get("svr_id") or prev_svr))
                if self._handle_media_message(dt, m_hints):
                    emitted += 1
            elif check_inplace_revoke:
                if ev_type == "message.revoked":
                    rev_payload = dict(dt)
                    if not rev_payload.get("svr_id") and prev_svr:
                        rev_payload["svr_id"] = prev_svr
                    self._record_tail_state(db_rel, table_name, lid, "message.revoked", "system", str(rev_payload.get("svr_id") or ""))
                    self.emit_event("message.revoked", rev_payload)
                    emitted += 1
                elif dt.get("msg_type") == "system":
                    txt = str(dt.get("text") or "")
                    if any(k in txt.lower() for k in ("撤回了一条消息", "recalled a message")):
                        rev_svr = prev_svr or str(dt.get("svr_id") or "")
                        self._record_tail_state(db_rel, table_name, lid, "message.revoked", "system", rev_svr)
                        self.emit_event(
                            "message.revoked",
                            {
                                "thread_id": effective_thread,
                                "svr_id": rev_svr,
                                "local_id": lid,
                                "replace_text": txt,
                            },
                        )
                        emitted += 1

        return emitted

    async def poll_once(self) -> int:
        """Scan message DBs once, applying first-login flood guard, tail mutation check, and emitting events."""
        self._refresh_contacts_if_needed(force=False)
        self._infer_self_identity()
        msg_dbs = self._list_message_dbs()
        emitted = 0
        any_db_readable = False
        incoming_ts_by_thread: dict[str, int] = {}

        for db_rel in msg_dbs:
            try:
                table_rows = self.pool.query(
                    db_rel,
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'",
                )
                any_db_readable = True
            except Exception as exc:
                logger.debug("Skipping unreadable message DB %s: %s", db_rel, exc)
                continue

            name_map = self._load_name2id_map(db_rel)
            for t_row in table_rows:
                table_name = str(t_row["name"])
                thread_id = name_map.get(table_name.lower(), "")
                cursor = self._get_cursor(db_rel, table_name)

                if cursor is None:
                    if not self.bootstrap_from_zero:
                        # Settled Decision #4: First-Login Flood Guard -> start at MAX(local_id)
                        max_rows = self.pool.query(
                            db_rel,
                            f'SELECT COALESCE(MAX(local_id), 0) AS max_id FROM "{table_name}"',
                        )
                        max_id = int(max_rows[0]["max_id"]) if max_rows else 0
                        self._set_cursor(db_rel, table_name, max_id)
                        self._seed_tail_window(db_rel, table_name, thread_id, name_map)
                        continue
                    cursor = 0
                    self._set_cursor(db_rel, table_name, 0)
                else:
                    emitted += self._check_tail_mutations(db_rel, table_name, cursor, thread_id, name_map)

                new_rows = self.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                    (cursor,),
                )
                if not new_rows:
                    continue

                max_seen = cursor
                for raw_row in new_rows:
                    row_local_id = int(raw_row.get("local_id", 0))
                    if row_local_id > max_seen:
                        max_seen = row_local_id

                    effective_thread = (
                        str(raw_row.get("thread_id") or "")
                        or thread_id
                        or table_name
                    )
                    # Resolve real_sender_id via Name2Id if present
                    enriched_row = dict(raw_row)
                    if not enriched_row.get("sender_id") and enriched_row.get("real_sender_id") is not None:
                        rsid = enriched_row["real_sender_id"]
                        mapped_sender = name_map.get(f"id:{rsid}", "")
                        if mapped_sender:
                            enriched_row["sender_id"] = mapped_sender

                    parsed = parse_wcdb_message(
                        enriched_row,
                        effective_thread,
                        self_wxid=self.self_wxid,
                        sender_name_resolver=self._resolve_sender_name,
                    )
                    event_type = parsed["event_type"]
                    data = parsed["data"]
                    media_hints = parsed["media_hints"]
                    self._record_tail_state(
                        db_rel,
                        table_name,
                        row_local_id,
                        event_type,
                        str(data.get("msg_type") or ""),
                        str(data.get("svr_id") or ""),
                    )

                    if event_type == "message.ignored":
                        continue

                    if event_type == "friend_request.created":
                        if self._record_and_emit_friend_request(data):
                            emitted += 1
                        continue

                    if event_type == "message.created":
                        data["is_muted"] = bool(
                            (self._contacts_cache.get(effective_thread) or {}).get("is_muted")
                            or self._session_mutes.get(effective_thread, False)
                        )
                        if not data.get("is_sender"):
                            msg_ts = int(data.get("create_time") or int(time.time()))
                            incoming_ts_by_thread[effective_thread] = max(
                                incoming_ts_by_thread.get(effective_thread, 0),
                                msg_ts,
                            )

                    if event_type == "message.created" and data.get("msg_type") in _MEDIA_MSG_TYPES:
                        self._enrich_sticker_cdn_meta(data, media_hints)
                        dispatched_now = self._handle_media_message(data, media_hints)
                        if dispatched_now:
                            emitted += 1
                    else:
                        self.emit_event(event_type, data)
                        emitted += 1

                self._set_cursor(db_rel, table_name, max_seen)

        emitted += self._poll_fmessage_table()

        sess_emitted, sess_readable = self._poll_session_updates(incoming_ts_by_thread)
        emitted += sess_emitted
        any_db_readable = any_db_readable or sess_readable

        sns_emitted, sns_readable = self._poll_sns_updates()
        emitted += sns_emitted
        any_db_readable = any_db_readable or sns_readable

        if any_db_readable or self._contacts_cache:
            self.is_ready = True

        return emitted

    def _record_and_emit_friend_request(self, data: dict[str, Any]) -> bool:
        """Persist and deduplicate an incoming friend request before emitting `friend_request.created`."""
        req_id = str(data.get("request_id") or "").strip()
        dedup_key = str(data.get("dedup_key") or req_id).strip()
        wxid = str(data.get("wxid") or "").strip()
        if not req_id or not wxid:
            return False
        create_time = int(data.get("create_time") or int(time.time()))
        payload_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with self._db_lock:
            existing = self._event_conn.execute(
                "SELECT 1 FROM friend_requests WHERE request_id = ? OR dedup_key = ? LIMIT 1",
                (req_id, dedup_key),
            ).fetchone()
            if existing is not None:
                return False
            self._event_conn.execute(
                """
                INSERT INTO friend_requests(request_id, dedup_key, wxid, create_time, data_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (req_id, dedup_key, wxid, create_time, payload_json),
            )
            self._event_conn.commit()
        self.emit_event("friend_request.created", data)
        return True

    def get_friend_request(self, request_id: str) -> dict[str, Any] | None:
        """Look up a previously emitted friend verification request by `request_id`."""
        clean_id = (request_id or "").strip()
        if not clean_id:
            return None
        with self._db_lock:
            row = self._event_conn.execute(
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

    def _poll_fmessage_table(self) -> int:
        """Poll `contact.db` `fmessage_msginfo` / `FMessageMsgInfo` for friend verification requests."""
        contact_db = self._find_contact_db()
        if not contact_db:
            return 0
        try:
            tables = {
                str(r["name"])
                for r in self.pool.query(contact_db, "SELECT name FROM sqlite_master WHERE type='table'")
                if r.get("name")
            }
        except Exception:
            return 0

        emitted = 0
        for tname in ("fmessage_msginfo", "FMessageMsgInfo"):
            if tname not in tables:
                continue
            cursor_key = f"__fmsg__:{tname}"
            cursor = self._get_cursor(contact_db, cursor_key)
            try:
                if cursor is None:
                    if not self.bootstrap_from_zero:
                        max_rows = self.pool.query(
                            contact_db,
                            f'SELECT COALESCE(MAX(rowid), 0) AS max_id FROM "{tname}"',
                        )
                        max_id = int(max_rows[0]["max_id"]) if max_rows else 0
                        self._set_cursor(contact_db, cursor_key, max_id)
                        continue
                    cursor = 0
                    self._set_cursor(contact_db, cursor_key, 0)

                rows = self.pool.query(
                    contact_db,
                    f'SELECT rowid AS _rid, * FROM "{tname}" WHERE rowid > ? ORDER BY rowid ASC',
                    (int(cursor),),
                )
            except Exception as exc:
                logger.debug("Skipping unreadable fmessage table %s.%s: %s", contact_db, tname, exc)
                continue

            max_seen = int(cursor)
            for row in rows:
                rid = int(row.get("_rid") or row.get("rowid") or 0)
                if rid > max_seen:
                    max_seen = rid
                is_sender_val = row.get("is_sender", row.get("isSender", 0))
                if is_sender_val is not None and int(is_sender_val or 0) != 0:
                    continue
                raw_msg = row.get("msg_content", row.get("msgContent", row.get("content", "")))
                dec_msg = decompress_wcdb_field(raw_msg)
                xml_str = (
                    dec_msg.decode("utf-8", errors="replace")
                    if isinstance(dec_msg, bytes)
                    else str(dec_msg or "")
                ).strip()
                if not xml_str:
                    continue
                talker = str(row.get("talker") or row.get("username") or "").strip()
                ctime = int(row.get("create_time", row.get("createTime", 0)) or 0)
                fr = parse_friend_request_xml(
                    xml_str,
                    local_id=rid,
                    create_time=ctime,
                    fallback_wxid=talker,
                )
                if fr is not None and self._record_and_emit_friend_request(fr):
                    emitted += 1
            if max_seen > int(cursor):
                self._set_cursor(contact_db, cursor_key, max_seen)
        return emitted

    def _poll_session_updates(self, incoming_ts_by_thread: dict[str, int] | None = None) -> tuple[int, bool]:
        """Poll `session.db` to detect mobile-read `unread_count > 0 -> 0` transitions (`session.read`)."""
        rows_by_wxid, readable = self._read_session_rows()
        if not readable:
            return 0, False

        if not self._session_initial_synced:
            for wxid, sinfo in rows_by_wxid.items():
                self._session_unreads[wxid] = int(sinfo["unread_count"])
                self._session_timestamps[wxid] = int(sinfo["last_timestamp"])
            self._session_initial_synced = True
            return 0, True

        emitted = 0
        inc_map = incoming_ts_by_thread or {}
        for wxid, sinfo in rows_by_wxid.items():
            curr_unread = int(sinfo["unread_count"])
            curr_ts = int(sinfo["last_timestamp"])
            prev_unread = self._session_unreads.get(wxid, 0)
            prev_ts = self._session_timestamps.get(wxid, 0)
            inc_ts = int(inc_map.get(wxid, 0))

            fast_phone_read = bool(inc_ts > 0 and curr_unread == 0 and curr_ts > prev_ts and curr_ts >= inc_ts)
            if (prev_unread > 0 and curr_unread == 0) or fast_phone_read:
                self.emit_event(
                    "session.read",
                    {
                        "thread_id": wxid,
                        "timestamp": curr_ts or int(time.time()),
                    },
                )
                emitted += 1

            self._session_unreads[wxid] = curr_unread
            self._session_timestamps[wxid] = curr_ts

        return emitted, True

    def _poll_sns_updates(self) -> tuple[int, bool]:
        """Poll `sns/sns.db` for new Moments interaction notices and timeline posts."""
        sns_db = self.sns.find_sns_db()
        if not sns_db:
            return 0, False

        emitted = 0
        readable = False

        # 1. Incoming interaction notifications (`SnsMessage_tmp3` / `SnsMessage`)
        msg_table = self.sns._find_message_table(sns_db)
        if msg_table:
            cols = self.sns._table_columns(sns_db, msg_table)
            id_col = "local_id" if "local_id" in cols else ("id" if "id" in cols else "rowid")
            cursor = self._get_cursor(sns_db, msg_table)
            try:
                if cursor is None:
                    if not self.bootstrap_from_zero:
                        max_rows = self.pool.query(
                            sns_db,
                            f'SELECT COALESCE(MAX("{id_col}"), 0) AS max_id FROM "{msg_table}"',
                        )
                        max_id = int(max_rows[0]["max_id"]) if max_rows else 0
                        self._set_cursor(sns_db, msg_table, max_id)
                        readable = True
                    else:
                        cursor = 0
                        self._set_cursor(sns_db, msg_table, 0)
                if cursor is not None:
                    new_rows = self.pool.query(
                        sns_db,
                        f'SELECT *, {id_col} AS _sort_id FROM "{msg_table}" WHERE "{id_col}" > ? ORDER BY "{id_col}" ASC',
                        (int(cursor),),
                    )
                    readable = True
                    max_seen = int(cursor)
                    for raw_row in new_rows:
                        lid = int(raw_row.get("_sort_id") or raw_row.get(id_col) or 0)
                        if lid > max_seen:
                            max_seen = lid
                        notice = self.sns._row_to_notice(raw_row)
                        if notice is None:
                            continue
                        if self.self_wxid and notice.get("from") == self.self_wxid:
                            continue
                        if notice.get("unread") is False:
                            continue
                        self.emit_event("moment_notice.committed", notice)
                        emitted += 1
                    if max_seen > int(cursor):
                        self._set_cursor(sns_db, msg_table, max_seen)
            except Exception as exc:
                logger.debug("Skipping unreadable sns message table %s.%s: %s", sns_db, msg_table, exc)

        # 2. Timeline posts (`SnsTimeLine` -> `moment.published` / `moment_feed.updated`)
        tl_table = self.sns._find_timeline_table(sns_db)
        if tl_table:
            tl_cursor_key = f"__tid__:{tl_table}"
            stored_s64 = self._get_cursor(sns_db, tl_cursor_key)
            try:
                if stored_s64 is None:
                    if not self.bootstrap_from_zero:
                        top_rows = self.pool.query(
                            sns_db,
                            f'SELECT tid FROM "{tl_table}" ORDER BY (tid < 0) DESC, tid DESC LIMIT 1',
                        )
                        top_u64 = tid_to_u64(top_rows[0]["tid"]) if top_rows else 0
                        self._set_cursor(sns_db, tl_cursor_key, u64_to_signed64(top_u64))
                        readable = True
                    else:
                        stored_s64 = 0
                        self._set_cursor(sns_db, tl_cursor_key, 0)
                if stored_s64 is not None:
                    last_u64 = tid_to_u64(stored_s64)
                    recent_rows = self.pool.query(
                        sns_db,
                        f'SELECT * FROM "{tl_table}" ORDER BY (tid < 0) DESC, tid DESC LIMIT 32',
                    )
                    readable = True
                    fresh: list[tuple[int, dict[str, Any]]] = []
                    for r in recent_rows:
                        r_u64 = tid_to_u64(r.get("tid", 0))
                        if r_u64 > last_u64:
                            fresh.append((r_u64, r))
                    if fresh:
                        fresh.sort(key=lambda pair: pair[0])
                        max_u64 = last_u64
                        for r_u64, r in fresh:
                            if r_u64 > max_u64:
                                max_u64 = r_u64
                            parsed = self.sns._parse_timeline_row(r)
                            if parsed is None:
                                continue
                            author = str(parsed.get("author") or "").strip()
                            if self.self_wxid and author == self.self_wxid:
                                self.emit_event(
                                    "moment.published",
                                    {
                                        "momentId": str(parsed["id"]),
                                        "author": author,
                                        "authorName": str(parsed.get("authorName") or ""),
                                        "createdAt": int(parsed.get("createdAt") or 0),
                                        "origin": "local",
                                    },
                                )
                            else:
                                self.emit_event(
                                    "moment_feed.updated",
                                    {
                                        "latestMomentId": str(parsed["id"]),
                                        "author": author,
                                        "authorName": str(parsed.get("authorName") or ""),
                                        "createdAt": int(parsed.get("createdAt") or 0),
                                    },
                                )
                            emitted += 1
                        if max_u64 > last_u64:
                            self._set_cursor(sns_db, tl_cursor_key, u64_to_signed64(max_u64))
            except Exception as exc:
                logger.debug("Skipping unreadable sns timeline table %s.%s: %s", sns_db, tl_table, exc)

        return emitted, readable

    def _locate_media_files(
        self,
        data: dict[str, Any],
        media_hints: dict[str, Any],
    ) -> tuple[Path | None, Path | None]:
        """Locate full and thumbnail local media files under `media_root` and account emoticon/cache dirs."""
        full_path: Path | None = None
        thumb_path: Path | None = None

        def _is_nonempty(p: Path) -> bool:
            try:
                return p.is_file() and p.stat().st_size > 0
            except OSError:
                return False

        account_root = self.pool.db_storage_dir.parent

        # 1. Explicit path hints from packed_info / BytesExtra
        for raw_hint in media_hints.get("paths", ()):
            p = Path(raw_hint)
            candidates = [p] if p.is_absolute() else [self.media_root / p, account_root / p]
            for cand in candidates:
                if _is_nonempty(cand):
                    name_low = cand.name.lower()
                    if "_t." in name_low or "thumb" in name_low:
                        thumb_path = thumb_path or cand
                    else:
                        full_path = full_path or cand

        # 2. Search by MD5 / local_stem / filename / svr_id under media_root and sibling emoticon/FileStorage dirs
        media_meta = data.get("media") or {}
        search_tokens: list[str] = []

        def _add_token(val: Any) -> None:
            tok = str(val or "").strip().lower()
            if tok and tok not in search_tokens:
                search_tokens.append(tok)

        _add_token(media_meta.get("md5"))
        _add_token(media_hints.get("md5"))
        for extra_md5 in media_hints.get("md5s") or ():
            _add_token(extra_md5)
        for raw_s in media_hints.get("strings") or ():
            st = str(raw_s or "").strip()
            if len(st) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in st):
                _add_token(st)
        _add_token(media_meta.get("filename"))
        _add_token(media_hints.get("filename"))
        _add_token(data.get("svr_id"))

        if search_tokens and (full_path is None or thumb_path is None):
            search_roots: list[Path] = []
            if self.media_root.exists():
                search_roots.append(self.media_root)
            for extra_name in ("emoticon", "CustomEmoticon", "FileStorage", "cache", "temp"):
                cand_dir = account_root / extra_name
                if cand_dir.is_dir() and cand_dir not in search_roots and not cand_dir.is_relative_to(self.media_root):
                    search_roots.append(cand_dir)

            for root_dir in search_roots:
                for cand in root_dir.rglob("*"):
                    if not _is_nonempty(cand):
                        continue
                    if cand.suffix.lower() in (".db", ".db-wal", ".db-shm", ".sqlite", ".json"):
                        continue
                    cname = cand.name.lower()
                    if not any(tok in cname for tok in search_tokens):
                        continue
                    if "_t." in cname or "thumb" in cname:
                        thumb_path = thumb_path or cand
                    else:
                        full_path = full_path or cand
                    if full_path is not None and thumb_path is not None:
                        break
                if full_path is not None and thumb_path is not None:
                    break

        return full_path, thumb_path

    def _is_dat_file(self, path: Path) -> bool:
        if path.suffix.lower() == ".dat":
            return True
        try:
            with path.open("rb") as fh:
                head = fh.read(16)
            return head[:6] in (V4_MAGIC_V1, V4_MAGIC_V2)
        except OSError:
            return False

    def _record_media_index(
        self,
        data: dict[str, Any],
        full_path: Path | None,
        thumb_path: Path | None,
    ) -> None:
        media = data.get("media") or {}
        target = full_path or thumb_path
        is_dat = 1 if (target is not None and self._is_dat_file(target)) else 0
        with self._db_lock:
            self._event_conn.execute(
                """
                INSERT INTO media_index(
                    msg_uid, thread_id, local_id, msg_type,
                    full_path, thumb_path, filename, mime, is_dat, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(msg_uid) DO UPDATE SET
                    full_path = excluded.full_path,
                    thumb_path = excluded.thumb_path,
                    filename = excluded.filename,
                    mime = excluded.mime,
                    is_dat = excluded.is_dat,
                    meta_json = excluded.meta_json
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
                    is_dat,
                    json.dumps(media, ensure_ascii=False),
                ),
            )
            self._event_conn.commit()

    def _finalize_media_event(
        self,
        data: dict[str, Any],
        full_path: Path | None,
        thumb_path: Path | None,
    ) -> None:
        media = dict(data.get("media") or {})
        media["available"] = full_path is not None
        media["has_thumb"] = thumb_path is not None
        if full_path is not None:
            try:
                media["size"] = full_path.stat().st_size
                if not self._is_dat_file(full_path):
                    with full_path.open("rb") as fh:
                        magic_mime = detect_media_mime(fh.read(16))
                    if magic_mime != "application/octet-stream":
                        media["mime"] = magic_mime
            except OSError:
                pass
        elif data.get("msg_type") == "sticker" and not media.get("cdn_url"):
            emo = self.lookup_emoticon(str(media.get("md5") or ""))
            if emo:
                cand_url = emo.get("cdn_url") or emo.get("thumb_url") or ""
                if cand_url.startswith(("http://", "https://")):
                    media["cdn_url"] = cand_url
        data["media"] = media
        self._record_media_index(data, full_path, thumb_path)
        self.emit_event("message.created", data)

    def _handle_media_message(
        self,
        data: dict[str, Any],
        media_hints: dict[str, Any],
    ) -> bool:
        full_path, thumb_path = self._locate_media_files(data, media_hints)
        if full_path is not None or self.media_wait_timeout <= 0:
            self._finalize_media_event(data, full_path, thumb_path)
            return True

        # Settled Decision #2: Non-blocking short backoff while waiting for file to land
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._finalize_media_event(data, full_path, thumb_path)
            return True

        task = loop.create_task(
            self._wait_for_media_and_emit(data, media_hints),
            name=f"media-wait-{data['msg_uid']}",
        )
        self._pending_media_tasks.add(task)
        task.add_done_callback(self._pending_media_tasks.discard)
        return False

    async def _wait_for_media_and_emit(
        self,
        data: dict[str, Any],
        media_hints: dict[str, Any],
    ) -> None:
        deadline = time.monotonic() + self.media_wait_timeout
        delay = 0.05
        full_path: Path | None = None
        thumb_path: Path | None = None

        while True:
            full_path, thumb_path = self._locate_media_files(data, media_hints)
            if full_path is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 1.6, 0.4)

        self._finalize_media_event(data, full_path, thumb_path)

    # ------------------------------------------------------------------
    # Contacts, group members, avatars, media & outbound confirmation
    # ------------------------------------------------------------------

    def _load_openim_contacts(self) -> dict[str, dict[str, Any]]:
        openim_db = self._find_openim_contact_db()
        if not openim_db:
            return {}
        try:
            tables = {
                str(r["name"])
                for r in self.pool.query(openim_db, "SELECT name FROM sqlite_master WHERE type='table'")
                if r.get("name")
            }
        except Exception:
            return {}

        wordings: dict[str, str] = {}
        for wtable in ("openim_wording_info", "OpenIMWordingInfo"):
            if wtable in tables:
                try:
                    for row in self.pool.query(openim_db, f'SELECT * FROM "{wtable}"'):
                        wid = str(row.get("wording_id") or row.get("wordingId") or "").strip()
                        wtxt = str(row.get("wording") or "").strip()
                        if wid and wtxt:
                            wordings[wid] = wtxt
                except Exception:
                    pass

        out: dict[str, dict[str, Any]] = {}
        for ctable in ("openim_contact", "OpenIMContact"):
            if ctable not in tables:
                continue
            try:
                rows = self.pool.query(openim_db, f'SELECT * FROM "{ctable}"')
            except Exception:
                continue
            for row in rows:
                wxid = str(row.get("username") or row.get("wxid") or "").strip()
                if not wxid:
                    continue
                nick = str(row.get("nick_name") or row.get("nickname") or "").strip()
                remark = str(row.get("remark") or "").strip()
                avatar_url = str(row.get("big_head_url") or row.get("small_head_url") or "").strip()
                wid = str(row.get("desc_wording_id") or row.get("wording_id") or "").strip()
                org = str(row.get("company") or row.get("organization") or wordings.get(wid, "")).strip()
                quan_pin = str(row.get("remark_quan_pin") or row.get("quan_pin") or "").strip()
                py_initial = str(
                    row.get("remark_pin_yin_initial")
                    or row.get("remark_py_initial")
                    or row.get("pin_yin_initial")
                    or row.get("py_initial")
                    or ""
                ).strip()
                entry: dict[str, Any] = {
                    "wxid": wxid,
                    "alias": "",
                    "nickname": nick,
                    "remark": remark,
                    "is_group": False,
                    "is_official_account": False,
                    "is_wecom": True,
                    "avatar_url": avatar_url,
                }
                if org:
                    entry["organization"] = org
                if quan_pin:
                    entry["quan_pin"] = quan_pin
                if py_initial:
                    entry["pinyin_initial"] = py_initial
                out[wxid] = entry
        return out

    def _refresh_contacts_if_needed(self, *, force: bool = False) -> None:
        if not force and self._contacts_cache and (time.monotonic() - self._contacts_loaded_at) < 5.0:
            return
        contact_db = self._find_contact_db()
        openim_entries = self._load_openim_contacts()
        self._read_session_rows()
        if not contact_db and not openim_entries:
            return

        rows: list[dict[str, Any]] = []
        room_meta: dict[str, dict[str, Any]] = {}
        if contact_db:
            try:
                rows = self.pool.query(contact_db, "SELECT * FROM contact")
            except Exception as exc:
                logger.debug("Contact query failed on %s: %s", contact_db, exc)
                if not openim_entries:
                    return
            try:
                ctables = {
                    str(r["name"])
                    for r in self.pool.query(contact_db, "SELECT name FROM sqlite_master WHERE type='table'")
                }
                if "chat_room" in ctables:
                    for r in self.pool.query(contact_db, "SELECT * FROM chat_room"):
                        rid = str(r.get("username") or r.get("room_id") or "").strip()
                        if not rid:
                            continue
                        owner = str(r.get("owner") or r.get("room_owner") or "").strip()
                        ann = str(r.get("announcement") or r.get("notice") or "").strip()
                        raw_mlist = str(r.get("member_list") or r.get("members") or "")
                        mcount = len([x for x in raw_mlist.split(";") if x.strip()]) if raw_mlist else 0
                        room_muted = False
                        if r.get("chatroom_notify") is not None:
                            room_muted = int(r.get("chatroom_notify") or 0) == 0
                        elif r.get("is_mute") is not None or r.get("is_muted") is not None:
                            room_muted = bool(int(r.get("is_mute") or r.get("is_muted") or 0))
                        room_meta[rid] = {
                            "owner": owner,
                            "announcement": ann,
                            "member_count": mcount,
                            "is_muted": room_muted,
                        }
                if "chat_room_info_detail" in ctables:
                    for r in self.pool.query(contact_db, "SELECT * FROM chat_room_info_detail"):
                        rid = str(
                            r.get("username")
                            or r.get("room_username")
                            or r.get("chat_room_name")
                            or r.get("room_id")
                            or ""
                        ).strip()
                        ann = str(r.get("announcement") or r.get("notice") or "").strip()
                        if rid and ann:
                            room_meta.setdefault(rid, {})["announcement"] = ann
            except Exception:
                pass

        contacts: dict[str, dict[str, Any]] = dict(openim_entries)
        for row in rows:
            wxid = str(row.get("username") or row.get("wxid") or "").strip()
            if not wxid:
                continue
            alias = str(row.get("alias") or "").strip()
            nickname = str(row.get("nick_name") or row.get("nickname") or "").strip()
            remark = str(row.get("remark") or "").strip()
            avatar_url = str(row.get("big_head_url") or row.get("small_head_url") or row.get("avatar_url") or "").strip()
            quan_pin = str(row.get("remark_quan_pin") or row.get("quan_pin") or "").strip()
            py_initial = str(
                row.get("remark_pin_yin_initial")
                or row.get("remark_py_initial")
                or row.get("pin_yin_initial")
                or row.get("py_initial")
                or ""
            ).strip()
            signature = str(row.get("signature") or row.get("sign") or "").strip()
            province = str(row.get("province") or "").strip()
            city = str(row.get("city") or "").strip()
            country = str(row.get("country") or "").strip()
            reg_parts = [
                p
                for p in (country if country.upper() not in ("", "CN", "CHN", "CHINA") and country != "中国" else "", province, city)
                if p
            ]
            region = " ".join(dict.fromkeys(reg_parts))
            verify_flag = int(row.get("verify_flag") or row.get("cert_flag") or 0)
            is_oa = wxid.startswith("gh_") or (not wxid.endswith("@chatroom") and not wxid.endswith("@openim") and verify_flag >= 8)
            contact_type_bits = int(row.get("type") or 0)
            contact_flag_bits = int(row.get("flag") or row.get("chatroom_flag") or 0)
            explicit_mute = row.get("is_muted", row.get("is_mute", row.get("mute_flag")))
            is_muted = bool(
                ((contact_type_bits & 0x200) != 0)
                or ((contact_flag_bits & 0x200) != 0)
                or (bool(int(explicit_mute)) if explicit_mute is not None else False)
                or bool(room_meta.get(wxid, {}).get("is_muted"))
                or bool(self._session_mutes.get(wxid, False))
            )

            entry: dict[str, Any] = {
                "wxid": wxid,
                "alias": alias,
                "nickname": nickname,
                "remark": remark,
                "is_group": wxid.endswith("@chatroom"),
                "is_official_account": is_oa,
                "is_muted": is_muted,
                "avatar_url": avatar_url,
            }
            if wxid.endswith("@openim"):
                entry["is_wecom"] = True
                prev_oim = openim_entries.get(wxid)
                if prev_oim and prev_oim.get("organization"):
                    entry["organization"] = prev_oim["organization"]
            if quan_pin:
                entry["quan_pin"] = quan_pin
            if py_initial:
                entry["pinyin_initial"] = py_initial
            if signature:
                entry["signature"] = signature
            if region:
                entry["region"] = region
            if wxid in room_meta:
                rm = room_meta[wxid]
                if rm.get("owner"):
                    entry["owner"] = rm["owner"]
                if rm.get("announcement"):
                    entry["announcement"] = rm["announcement"]
                if rm.get("member_count"):
                    entry["member_count"] = rm["member_count"]
            contacts[wxid] = entry

        prev_contacts = self._contacts_cache
        was_synced = self._contacts_initial_synced
        self._contacts_cache = contacts
        self._contacts_loaded_at = time.monotonic()
        self._contacts_initial_synced = True
        if contacts:
            self.is_ready = True
        self._infer_self_identity()

        # Emit `contact.updated` when existing contact remark/nickname/alias/avatar changes after startup
        if was_synced and prev_contacts:
            for wxid, entry in contacts.items():
                old = prev_contacts.get(wxid)
                if old is not None and (
                    old.get("remark") != entry.get("remark")
                    or old.get("nickname") != entry.get("nickname")
                    or old.get("alias") != entry.get("alias")
                    or old.get("avatar_url") != entry.get("avatar_url")
                    or old.get("is_muted") != entry.get("is_muted")
                ):
                    self.emit_event("contact.updated", entry)

    def _infer_self_identity(self) -> None:
        """Auto-discover `self_wxid` and `self_nickname` from account directory & contacts."""
        if not self.self_wxid:
            parent_name = self.pool.db_storage_dir.parent.name.strip()
            if parent_name:
                if parent_name in self._contacts_cache:
                    self.self_wxid = parent_name
                else:
                    # Match `<wxid>_<suffix>` against known contacts (prefer longest match)
                    prefix_matches = [
                        wxid
                        for wxid in self._contacts_cache
                        if not wxid.endswith("@chatroom")
                        and not wxid.startswith("gh_")
                        and parent_name.startswith(f"{wxid}_")
                    ]
                    if prefix_matches:
                        self.self_wxid = max(prefix_matches, key=len)
                    elif parent_name.startswith("wxid_"):
                        m = re.match(r"^(wxid_[^_]+)_[0-9a-fA-F]{4}$", parent_name)
                        self.self_wxid = m.group(1) if m else parent_name

        if self.self_wxid and not self.self_nickname:
            self_contact = self._contacts_cache.get(self.self_wxid)
            if self_contact and self_contact.get("nickname"):
                self.self_nickname = str(self_contact["nickname"])

    def get_contacts(self) -> list[dict[str, Any]]:
        """Return all known contacts from `contact.db` and `openim_contact.db`."""
        self._refresh_contacts_if_needed(force=True)
        return sorted(self._contacts_cache.values(), key=lambda c: c["wxid"])

    def resolve_contact_target(self, thread_id: str) -> dict[str, Any] | None:
        """Resolve disambiguated `search_term` and valid `expected_titles` for UI sending."""
        self._refresh_contacts_if_needed(force=False)
        contact = self._contacts_cache.get(thread_id)
        if contact is None:
            self._refresh_contacts_if_needed(force=True)
            contact = self._contacts_cache.get(thread_id)
        if contact is None:
            return None

        all_contacts = list(self._contacts_cache.values())
        alias = contact["alias"]
        remark = contact["remark"]
        nickname = contact["nickname"]
        is_group = bool(contact["is_group"])

        alias_counts: dict[str, int] = {}
        remark_counts: dict[str, int] = {}
        nick_counts: dict[str, int] = {}
        for c in all_contacts:
            if c["alias"]:
                alias_counts[c["alias"]] = alias_counts.get(c["alias"], 0) + 1
            if c["remark"]:
                remark_counts[c["remark"]] = remark_counts.get(c["remark"], 0) + 1
            if c["nickname"]:
                nick_counts[c["nickname"]] = nick_counts.get(c["nickname"], 0) + 1

        if is_group:
            search_term = remark or nickname or thread_id
        else:
            if alias and alias_counts.get(alias, 0) == 1:
                search_term = alias
            elif remark and remark_counts.get(remark, 0) == 1:
                search_term = remark
            elif nickname and nick_counts.get(nickname, 0) == 1:
                search_term = nickname
            else:
                search_term = thread_id

        expected_titles: list[str] = []
        for title in (remark, nickname, alias):
            if title and title not in expected_titles:
                expected_titles.append(title)
        if not expected_titles:
            expected_titles.append(thread_id)

        return {
            "thread_id": thread_id,
            "search_term": search_term,
            "expected_titles": expected_titles,
            "is_group": is_group,
        }

    def get_group_members(self, room_id: str) -> dict[str, Any] | None:
        """Return group title, owner/announcement metadata, and member list for `room_id` (`*@chatroom`)."""
        self._refresh_contacts_if_needed(force=False)
        contact_db = self._find_contact_db()
        group_contact = self._contacts_cache.get(room_id)
        title = ""
        owner = ""
        announcement = ""
        if group_contact:
            title = group_contact["remark"] or group_contact["nickname"] or room_id
            owner = str(group_contact.get("owner") or "")
            announcement = str(group_contact.get("announcement") or "")

        members: list[dict[str, Any]] = []
        if contact_db is not None:
            try:
                tables = {
                    r["name"]
                    for r in self.pool.query(
                        contact_db, "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if "chatroom_member" in tables:
                    rows = self.pool.query(
                        contact_db,
                        "SELECT * FROM chatroom_member WHERE room_id = ?",
                        (room_id,),
                    )
                    for row in rows:
                        wxid = str(row.get("wxid") or row.get("username") or "").strip()
                        if not wxid:
                            continue
                        c = self._contacts_cache.get(wxid, {})
                        nick = str(row.get("nickname") or c.get("nickname") or wxid)
                        disp = str(row.get("display_name") or c.get("remark") or nick)
                        members.append(
                            {
                                "wxid": wxid,
                                "nickname": nick,
                                "display_name": disp,
                                "avatar_url": str(row.get("avatar_url") or c.get("avatar_url") or ""),
                            }
                        )
                if "chat_room" in tables:
                    rows = self.pool.query(
                        contact_db,
                        "SELECT * FROM chat_room WHERE username = ?",
                        (room_id,),
                    )
                    if rows:
                        r = rows[0]
                        owner = owner or str(r.get("owner") or r.get("room_owner") or "").strip()
                        announcement = announcement or str(r.get("announcement") or r.get("notice") or "").strip()
                        if not members:
                            raw_list = r.get("member_list") or r.get("members") or ""
                            disp_list = str(r.get("display_name_list") or "")
                            wxids: list[str] = []
                            disp_names: list[str] = []
                            if isinstance(raw_list, str) and raw_list:
                                wxids = [x.strip() for x in raw_list.split(";") if x.strip()]
                                disp_names = disp_list.split(";") if disp_list else []
                            elif r.get("ext_buffer"):
                                ext_raw = decompress_wcdb_field(r["ext_buffer"])
                                if isinstance(ext_raw, bytes):
                                    strs = extract_protobuf_strings(ext_raw)
                                    wxids = [s for s in strs if s.startswith("wxid_") or "@" not in s and len(s) >= 4]
                            for idx, wxid in enumerate(wxids):
                                c = self._contacts_cache.get(wxid, {})
                                nick = str(c.get("nickname") or wxid)
                                disp = (
                                    disp_names[idx].strip()
                                    if idx < len(disp_names) and disp_names[idx].strip()
                                    else str(c.get("remark") or nick)
                                )
                                members.append(
                                    {
                                        "wxid": wxid,
                                        "nickname": nick,
                                        "display_name": disp,
                                        "avatar_url": str(c.get("avatar_url") or ""),
                                    }
                                )
            except Exception as exc:
                logger.debug("Group member query failed for %s: %s", room_id, exc)

        if group_contact is None and not members:
            return None

        result: dict[str, Any] = {
            "room_id": room_id,
            "title": title or room_id,
            "members": members,
        }
        if owner:
            result["owner"] = owner
        if announcement:
            result["announcement"] = announcement
        return result

    def get_avatar(self, wx_id: str) -> tuple[bytes, str] | None:
        """Fetch raw avatar image bytes and MIME type for `wx_id` across WeChat 4.x `head_image` schemas."""
        head_db = self._find_head_image_db()
        if head_db is not None:
            try:
                tables = {
                    str(r["name"])
                    for r in self.pool.query(head_db, "SELECT name FROM sqlite_master WHERE type='table'")
                    if r.get("name")
                }
                queries: list[tuple[str, str]] = []
                if "head_image" in tables:
                    queries.append(("head_image", "username"))
                for alt_table, alt_col in (
                    ("ContactHeadImg1", "usrName"),
                    ("contact_head_img", "username"),
                    ("ContactHeadImgUrl", "usrName"),
                ):
                    if alt_table in tables:
                        queries.append((alt_table, alt_col))

                for tname, key_col in queries:
                    rows = self.pool.query(
                        head_db,
                        f'SELECT * FROM "{tname}" WHERE "{key_col}" = ? LIMIT 1',
                        (wx_id,),
                    )
                    if not rows:
                        continue
                    row = rows[0]
                    for buf_col in ("image_buffer", "big_head_buf", "small_head_buf", "smallHeadBuf", "buf"):
                        blob = row.get(buf_col)
                        if blob:
                            raw = bytes(blob)
                            mime = detect_media_mime(raw)
                            if mime == "application/octet-stream":
                                mime = "image/jpeg"
                            return raw, mime
            except Exception as exc:
                logger.debug("Avatar query failed for %s: %s", wx_id, exc)
        return None

    def resolve_media(self, msg_uid: str, tier: str = "full") -> dict[str, Any] | None:
        """Resolve local file metadata for `GET /v1/media/{msg_uid}?tier=thumb|full`."""
        with self._db_lock:
            row = self._event_conn.execute(
                """
                SELECT thread_id, local_id, msg_type, full_path, thumb_path,
                       filename, mime, is_dat, meta_json
                FROM media_index WHERE msg_uid = ?
                """,
                (msg_uid,),
            ).fetchone()
        if row is None:
            return None

        thread_id, local_id, msg_type, full_s, thumb_s, filename, mime, is_dat, meta_json = row
        chosen_s = thumb_s if tier == "thumb" and thumb_s else full_s
        if tier == "thumb" and not chosen_s:
            chosen_s = full_s
        if not chosen_s:
            return None

        path = Path(chosen_s)
        if not path.is_file():
            return None

        actual_is_dat = bool(is_dat) or self._is_dat_file(path)
        if actual_is_dat:
            self._maybe_ensure_dat_aes_key(path)
        resolved_mime = mime or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return {
            "msg_uid": msg_uid,
            "thread_id": thread_id,
            "local_id": int(local_id),
            "msg_type": msg_type,
            "path": path,
            "filename": filename or path.name,
            "mime": resolved_mime,
            "size": path.stat().st_size,
            "is_dat": actual_is_dat,
            "xor_key": self.dat_xor_key,
            "aes_key": self.dat_aes_key,
            "meta": json.loads(meta_json) if meta_json else {},
        }

    def _maybe_ensure_dat_aes_key(self, path: Path) -> None:
        """Lazily recover V4 V2 `.dat` 16-byte AES key on first V2 file access if still unset."""
        if self.dat_aes_key is not None or self.ensure_dat_aes_key_fn is None:
            return
        try:
            with path.open("rb") as fh:
                head = fh.read(6)
        except OSError:
            return
        if head != V4_MAGIC_V2:
            return
        now = time.monotonic()
        if (now - self._last_dat_aes_probe_at) < 10.0:
            return
        self._last_dat_aes_probe_at = now
        try:
            recovered = self.ensure_dat_aes_key_fn()
        except Exception as exc:
            logger.debug("On-demand V4 V2 .dat AES key extraction failed: %s", exc)
            return
        if recovered is not None and len(recovered) == 16:
            self.dat_aes_key = recovered

    def resolve_history_item_media(
        self,
        msg_uid: str,
        item_id: str,
        tier: str = "full",
    ) -> dict[str, Any] | None:
        """Resolve local disk attachment (`Rec/` or MD5 cache) for a `49/19` chat-history sub-item."""
        uid_s = (msg_uid or "").strip()
        iid_s = (item_id or "").strip()
        if not uid_s or not re.fullmatch(r"\d+(?:_\d+){0,4}", iid_s):
            return None
        thread_id, sep, local_s = uid_s.rpartition(":")
        if not sep or not thread_id or not local_s.isdigit():
            return None

        msg_item = self.get_message_item(thread_id, msg_uid=uid_s)
        if not isinstance(msg_item, dict):
            return None
        ch = msg_item.get("chat_history")
        if not isinstance(ch, dict) or not isinstance(ch.get("items"), list):
            return None

        indices = [int(seg) for seg in iid_s.split("_")]
        cur_list: list[Any] = ch["items"]
        target: dict[str, Any] | None = None
        for depth_idx, pos in enumerate(indices):
            if pos < 0 or pos >= len(cur_list) or not isinstance(cur_list[pos], dict):
                return None
            node = cur_list[pos]
            if depth_idx == len(indices) - 1:
                target = node
            else:
                nested = node.get("nested_items")
                if not isinstance(nested, list):
                    return None
                cur_list = nested
        if target is None:
            return None

        item_type = str(target.get("type") or "").strip()
        if item_type not in {"image", "video", "file", "sticker", "video_channel"}:
            return None

        account_root = self.pool.db_storage_dir.parent
        allowed_roots: list[Path] = []
        for root_cand in (self.media_root, account_root):
            try:
                allowed_roots.append(root_cand.resolve())
            except OSError:
                continue

        def _confined_nonempty(p: Path) -> Path | None:
            try:
                rp = p.resolve()
                if not rp.is_file() or rp.stat().st_size <= 0:
                    return None
                if not any(rp.is_relative_to(ar) for ar in allowed_roots):
                    return None
                return rp
            except OSError:
                return None

        full_path: Path | None = None
        thumb_path: Path | None = None

        # 1. Confined explicit XML path hints (`datasrcpath` / `thumbsourcepath`)
        for hint_key, is_thumb_hint in (("source_path", False), ("thumb_path", True)):
            raw_hint = str(target.get(hint_key) or "").strip()
            if not raw_hint:
                continue
            hp = Path(raw_hint)
            cands = [hp] if hp.is_absolute() else [self.media_root / hp, account_root / hp]
            for c in cands:
                valid = _confined_nonempty(c)
                if valid is not None:
                    if is_thumb_hint:
                        thumb_path = thumb_path or valid
                    else:
                        full_path = full_path or valid
                    break

        data_id = str(target.get("data_id") or "").strip().lower()
        md5 = str(target.get("md5") or "").strip().lower()
        thumb_md5 = str(target.get("thumb_md5") or "").strip().lower()
        svr_id = str(msg_item.get("svr_id") or "").strip().lower()
        from_svr_id = str(target.get("from_svr_id") or "").strip()
        raw_title = str(target.get("title") or "").strip()
        clean_title_name = Path(raw_title).name.strip() if raw_title else ""

        def _classify_candidate(cand: Path, *, in_msg_rec: bool = False) -> None:
            nonlocal full_path, thumb_path
            if cand.suffix.lower() in (".db", ".db-wal", ".db-shm", ".sqlite", ".json"):
                return
            valid = _confined_nonempty(cand)
            if valid is None:
                return
            name_low = valid.name.lower()
            stem_low = valid.stem.lower()
            parts_low = [seg.lower() for seg in valid.parts]

            is_thumb = bool(
                (thumb_md5 and thumb_md5 in name_low)
                or stem_low.endswith("_t")
                or "_t." in name_low
                or "thumb" in name_low
                or "t" in parts_low
            )
            matched = False
            if data_id and (
                stem_low in (data_id, f"{data_id}_t")
                or name_low.startswith((f"{data_id}.", f"{data_id}_t."))
                or data_id in parts_low
            ):
                matched = True
            elif md5 and md5 in name_low:
                matched = True
            elif thumb_md5 and thumb_md5 in name_low:
                matched = True
            elif in_msg_rec and clean_title_name and name_low == clean_title_name.lower():
                matched = True

            if not matched:
                return
            if is_thumb:
                thumb_path = thumb_path or valid
            else:
                full_path = full_path or valid

        # 2. Scan official WeChat 4.x `msg/attach/<md5(thread_id)>/**/Rec/**` directories first
        if (full_path is None or thumb_path is None) and (data_id or md5 or thumb_md5 or clean_title_name):
            thread_md5 = hashlib.md5(thread_id.encode("utf-8")).hexdigest().lower()
            attach_bases: list[Path] = []
            for base_cand in (
                self.media_root / "attach" / thread_md5,
                account_root / "msg" / "attach" / thread_md5,
                self.media_root / thread_md5,
            ):
                if base_cand.is_dir() and base_cand not in attach_bases:
                    attach_bases.append(base_cand)

            for abase in attach_bases:
                for rec_dir in abase.rglob("Rec"):
                    if not rec_dir.is_dir():
                        continue
                    # Prioritize `<Rec>/<local_id>` and `<Rec>/<svr_id>` subfolders first
                    prioritized_dirs: list[tuple[Path, bool]] = []
                    for tok in (local_s, svr_id):
                        if tok and (rec_dir / tok).is_dir():
                            prioritized_dirs.append((rec_dir / tok, True))
                    prioritized_dirs.append((rec_dir, False))
                    for sub_root, is_exact_msg in prioritized_dirs:
                        for cand in sub_root.rglob("*"):
                            _classify_candidate(cand, in_msg_rec=is_exact_msg)
                            if full_path is not None and thumb_path is not None:
                                break
                        if full_path is not None and thumb_path is not None:
                            break
                if full_path is not None and thumb_path is not None:
                    break

        # 3. Cross-match `media_index` by `from_svr_id` / `md5`, then account media/emoticon caches by MD5
        if (full_path is None or thumb_path is None) and (md5 or thumb_md5 or from_svr_id):
            if md5:
                with self._db_lock:
                    idx_rows = self._event_conn.execute(
                        "SELECT full_path, thumb_path FROM media_index WHERE lower(meta_json) LIKE ? LIMIT 5",
                        (f"%{md5}%",),
                    ).fetchall()
                for f_s, t_s in idx_rows:
                    if full_path is None and f_s:
                        full_path = _confined_nonempty(Path(f_s))
                    if thumb_path is None and t_s:
                        thumb_path = _confined_nonempty(Path(t_s))
            if (full_path is None or thumb_path is None) and (md5 or thumb_md5):
                search_roots: list[Path] = []
                if self.media_root.is_dir():
                    search_roots.append(self.media_root)
                for extra_name in ("emoticon", "CustomEmoticon", "FileStorage", "cache"):
                    cdir = account_root / extra_name
                    if cdir.is_dir() and cdir not in search_roots:
                        search_roots.append(cdir)
                for sroot in search_roots:
                    for cand in sroot.rglob("*"):
                        cname = cand.name.lower()
                        if (md5 and md5 in cname) or (thumb_md5 and thumb_md5 in cname):
                            _classify_candidate(cand, in_msg_rec=False)
                            if full_path is not None and thumb_path is not None:
                                break
                    if full_path is not None and thumb_path is not None:
                        break

        if tier == "thumb":
            chosen = thumb_path or (full_path if item_type in {"image", "sticker"} else None)
        else:
            chosen = full_path
        if chosen is None:
            return None

        actual_is_dat = self._is_dat_file(chosen)
        ext = str(target.get("ext") or "").strip().lstrip(".")
        if clean_title_name:
            filename = clean_title_name
        elif ext and not chosen.name.lower().endswith(f".{ext.lower()}") and not actual_is_dat:
            filename = f"{chosen.stem}.{ext}"
        else:
            filename = chosen.name

        resolved_mime = ""
        if not actual_is_dat:
            try:
                with chosen.open("rb") as fh:
                    magic_mime = detect_media_mime(fh.read(16))
                if magic_mime != "application/octet-stream":
                    resolved_mime = magic_mime
            except OSError:
                pass
            if not resolved_mime:
                resolved_mime = (
                    mimetypes.guess_type(filename)[0]
                    or mimetypes.guess_type(chosen.name)[0]
                    or "application/octet-stream"
                )

        if actual_is_dat:
            self._maybe_ensure_dat_aes_key(chosen)

        return {
            "msg_uid": uid_s,
            "item_id": iid_s,
            "thread_id": thread_id,
            "local_id": int(local_s),
            "msg_type": item_type,
            "path": chosen,
            "filename": filename,
            "mime": resolved_mime,
            "size": chosen.stat().st_size,
            "is_dat": actual_is_dat,
            "xor_key": self.dat_xor_key,
            "aes_key": self.dat_aes_key,
        }

    def _find_thread_table(self, thread_id: str) -> tuple[str, str] | None:
        expected_table = f"msg_{hashlib.md5(thread_id.encode('utf-8')).hexdigest().lower()}"
        for db_rel in self._list_message_dbs():
            try:
                rows = self.pool.query(
                    db_rel,
                    "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) = ?",
                    (expected_table,),
                )
                if rows:
                    return db_rel, str(rows[0]["name"])
            except Exception:
                continue
        return None

    def get_max_local_id(self, thread_id: str) -> int:
        """Return current `MAX(local_id)` for `Msg_<md5(thread_id)>`, or 0 if absent."""
        found = self._find_thread_table(thread_id)
        if found is None:
            return 0
        db_rel, table_name = found
        try:
            rows = self.pool.query(
                db_rel,
                f'SELECT COALESCE(MAX(local_id), 0) AS max_id FROM "{table_name}"',
            )
            return int(rows[0]["max_id"]) if rows else 0
        except Exception:
            return 0

    def _query_outbound_list_after(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        found = self._find_thread_table(thread_id)
        if found is None:
            return []
        db_rel, table_name = found
        try:
            cols = self._table_columns(db_rel, table_name)
            rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                (int(after_local_id),),
            )
        except Exception:
            return []

        name_map = self._load_name2id_map(db_rel)
        out: list[dict[str, Any]] = []
        for row in rows:
            is_outbound = False
            if "is_sender" in cols and row.get("is_sender") is not None:
                is_outbound = bool(int(row["is_sender"]))
            elif "IsSender" in cols and row.get("IsSender") is not None:
                is_outbound = bool(int(row["IsSender"]))
            elif self.self_wxid and row.get("real_sender_id") is not None:
                mapped = name_map.get(f"id:{row['real_sender_id']}", "")
                is_outbound = mapped == self.self_wxid
            if not is_outbound:
                continue

            local_id = int(row["local_id"])
            svr_raw = row.get("server_id", row.get("svr_id", row.get("MsgSvrID", "")))
            svr_id = "" if svr_raw is None else str(svr_raw)
            out.append(
                {
                    "local_id": local_id,
                    "svr_id": svr_id,
                    "msg_uid": f"{thread_id}:{local_id}",
                }
            )
            if limit is not None and len(out) >= limit:
                break
        return out

    def _query_outbound_after(self, thread_id: str, after_local_id: int) -> dict[str, Any] | None:
        hits = self._query_outbound_list_after(thread_id, after_local_id, limit=1)
        return hits[0] if hits else None

    async def wait_for_outbound_message(
        self,
        thread_id: str,
        after_local_id: int,
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        """Wait for an outbound (`is_sender=1`) row with `local_id > after_local_id`."""
        hits = await self.wait_for_outbound_messages(thread_id, after_local_id, expected_count=1, timeout=timeout)
        return hits[0] if hits else None

    async def wait_for_outbound_messages(
        self,
        thread_id: str,
        after_local_id: int,
        expected_count: int = 1,
        timeout: float = 12.0,
    ) -> list[dict[str, Any]]:
        """Wait for up to `expected_count` outbound (`is_sender=1`) rows with `local_id > after_local_id`.

        Returns all confirmed outbound rows up to `expected_count` in `local_id ASC` order
        (returns partial list `0 <= len < expected_count` if `timeout` elapses first).
        """
        need = max(1, int(expected_count))
        hits = self._query_outbound_list_after(thread_id, after_local_id, limit=need)
        if len(hits) >= need:
            return hits[:need]

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            waiter = asyncio.Event()
            self._wal_waiters.append(waiter)
            try:
                hits = self._query_outbound_list_after(thread_id, after_local_id, limit=need)
                if len(hits) >= need:
                    return hits[:need]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return hits
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=min(self.poll_interval, remaining))
                except TimeoutError:
                    pass
            finally:
                try:
                    self._wal_waiters.remove(waiter)
                except ValueError:
                    pass

    def _query_payment_claim_after(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        kind: str,
    ) -> dict[str, Any] | None:
        found = self._find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found
        try:
            rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                (int(after_local_id),),
            )
        except Exception:
            return None

        norm_kind = kind.strip().lower()
        for row in rows:
            parsed = parse_wcdb_message(
                dict(row),
                thread_id,
                self_wxid=self.self_wxid,
                sender_name_resolver=self._resolve_sender_name,
            )
            data = parsed.get("data") or {}
            msg_type = str(data.get("msg_type") or "")
            text = str(data.get("text") or "")
            payment = data.get("payment") if isinstance(data.get("payment"), dict) else {}

            matched = False
            if norm_kind == "transfer":
                if payment.get("paysubtype") == 3 or any(k in text for k in ("已收款", "已接收", "你已收款")):
                    matched = True
            elif norm_kind == "red_packet":
                if msg_type == "system" and any(k in text for k in ("领取了", "红包")):
                    matched = True

            if matched:
                local_id = int(row["local_id"])
                svr_raw = row.get("server_id", row.get("svr_id", row.get("MsgSvrID", "")))
                svr_id = "" if svr_raw is None else str(svr_raw)
                return {
                    "confirmed": True,
                    "local_id": local_id,
                    "svr_id": svr_id,
                    "msg_uid": f"{thread_id}:{local_id}",
                    "summary": text or ("已确认收款" if norm_kind == "transfer" else "已领取红包"),
                }
        return None

    async def wait_for_payment_claim(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        kind: str,
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        """Wait for a WCDB transfer-accepted (`paysubtype=3`) or red-packet-claimed (`10000`) row."""
        hit = self._query_payment_claim_after(thread_id, after_local_id, kind=kind)
        if hit is not None:
            return hit

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            waiter = asyncio.Event()
            self._wal_waiters.append(waiter)
            try:
                hit = self._query_payment_claim_after(thread_id, after_local_id, kind=kind)
                if hit is not None:
                    return hit
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=min(self.poll_interval, remaining))
                except TimeoutError:
                    pass
            finally:
                try:
                    self._wal_waiters.remove(waiter)
                except ValueError:
                    pass

    def _is_row_outbound(
        self,
        row: dict[str, Any],
        cols: set[str],
        name_map: dict[str, str],
    ) -> bool:
        if "is_sender" in cols and row.get("is_sender") is not None:
            return bool(int(row["is_sender"]))
        if "IsSender" in cols and row.get("IsSender") is not None:
            return bool(int(row["IsSender"]))
        if self.self_wxid and row.get("real_sender_id") is not None:
            return name_map.get(f"id:{row['real_sender_id']}", "") == self.self_wxid
        return False

    def inspect_revocable_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        now_ts: float | int | None = None,
    ) -> dict[str, Any] | None:
        """Inspect a message row in `Msg_<md5(thread_id)>` for remote recall eligibility and viewport offset."""
        found = self._find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found

        target_local_id = 0
        clean_uid = (msg_uid or "").strip()
        if clean_uid:
            tail = clean_uid.rsplit(":", 1)[-1].strip()
            if tail.isdigit():
                target_local_id = int(tail)
        clean_svr = (svr_id or "").strip()

        try:
            cols = self._table_columns(db_rel, table_name)
            target_row: dict[str, Any] | None = None
            if target_local_id > 0:
                rows = self.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                    (target_local_id,),
                )
                if rows:
                    target_row = dict(rows[0])
            if target_row is None and clean_svr:
                svr_col = next((c for c in ("server_id", "svr_id", "MsgSvrID") if c in cols), None)
                if svr_col is not None:
                    rows = self.pool.query(
                        db_rel,
                        f'SELECT * FROM "{table_name}" WHERE CAST("{svr_col}" AS TEXT) = ? ORDER BY local_id DESC LIMIT 1',
                        (clean_svr,),
                    )
                    if rows:
                        target_row = dict(rows[0])
        except Exception:
            return None

        if target_row is None:
            return None

        name_map = self._load_name2id_map(db_rel)
        parsed = parse_wcdb_message(
            dict(target_row),
            thread_id,
            self_wxid=self.self_wxid,
            sender_name_resolver=self._resolve_sender_name,
        )
        event_type = str(parsed.get("event_type") or "")
        data = parsed.get("data") or {}
        local_id = int(target_row["local_id"])
        resolved_svr = str(data.get("svr_id") or clean_svr or "")
        msg_type = str(data.get("msg_type") or "unknown")
        is_outbound = self._is_row_outbound(target_row, cols, name_map) or bool(data.get("is_sender"))

        if not is_outbound:
            return {
                "eligible": False,
                "reason": "not_sender",
                "local_id": local_id,
                "svr_id": resolved_svr,
                "msg_type": msg_type,
            }

        if event_type == "message.revoked" or msg_type in {"transfer", "red_packet", "system", "pat"}:
            return {
                "eligible": False,
                "reason": "unsupported_type",
                "local_id": local_id,
                "svr_id": resolved_svr,
                "msg_type": msg_type,
            }

        create_time = int(
            data.get("create_time")
            or target_row.get("create_time")
            or target_row.get("CreateTime")
            or 0
        )
        now_sec = float(time.time() if now_ts is None else now_ts)
        # Official WeChat recall limits: 2 minutes (120s) for standard messages, 3 hours (10800s) for files.
        window_sec = 10800.0 if msg_type == "file" else 120.0
        if create_time > 0 and (now_sec - create_time) > window_sec:
            return {
                "eligible": False,
                "reason": "expired",
                "local_id": local_id,
                "svr_id": resolved_svr,
                "msg_type": msg_type,
            }

        outbound_offset = 0
        total_offset = 0
        try:
            later_rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                (local_id,),
            )
            type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
            for lrow in later_rows:
                raw_t = int(lrow.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0
                if raw_t in (10000, 10002):
                    continue
                total_offset += 1
                if self._is_row_outbound(lrow, cols, name_map):
                    outbound_offset += 1
        except Exception:
            pass

        return {
            "eligible": True,
            "reason": "",
            "local_id": local_id,
            "svr_id": resolved_svr,
            "msg_type": msg_type,
            "text": str(data.get("text") or ""),
            "outbound_offset": outbound_offset,
            "total_offset": total_offset,
        }

    def _query_revoke_confirm(
        self,
        thread_id: str,
        target_local_id: int,
        after_local_id: int,
        *,
        svr_id: str = "",
    ) -> dict[str, Any] | None:
        found = self._find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found
        clean_svr = (svr_id or "").strip()

        try:
            # 1. Check if WeChat mutated or deleted the target row in-place (`local_type` -> 10000/10002)
            if target_local_id > 0:
                t_rows = self.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                    (int(target_local_id),),
                )
                if not t_rows:
                    return {"confirmed": True, "local_id": target_local_id, "svr_id": clean_svr}
                t_row = dict(t_rows[0])
                raw_type = int(t_row.get("local_type", t_row.get("type", t_row.get("Type", 0))) or 0) & 0xFFFFFFFF
                parsed_t = parse_wcdb_message(
                    t_row,
                    thread_id,
                    self_wxid=self.self_wxid,
                    sender_name_resolver=self._resolve_sender_name,
                )
                ev_t = str(parsed_t.get("event_type") or "")
                dt_t = parsed_t.get("data") or {}
                txt_t = str(dt_t.get("text") or dt_t.get("replace_text") or "").lower()
                if ev_t == "message.revoked" or (
                    raw_type in (10000, 10002) and any(k in txt_t for k in ("撤回", "recalled", "revoked"))
                ):
                    return {"confirmed": True, "local_id": target_local_id, "svr_id": clean_svr}

            # 2. Check if WeChat appended a new 10000/10002 revoke row after `after_local_id`
            new_rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                (int(after_local_id),),
            )
            for nrow in new_rows:
                parsed_n = parse_wcdb_message(
                    dict(nrow),
                    thread_id,
                    self_wxid=self.self_wxid,
                    sender_name_resolver=self._resolve_sender_name,
                )
                ev_n = str(parsed_n.get("event_type") or "")
                dt_n = parsed_n.get("data") or {}
                if ev_n == "message.revoked":
                    rev_svr = str(dt_n.get("svr_id") or "")
                    if not clean_svr or not rev_svr or rev_svr == clean_svr:
                        return {
                            "confirmed": True,
                            "local_id": int(nrow["local_id"]),
                            "svr_id": rev_svr or clean_svr,
                        }
                elif str(dt_n.get("msg_type") or "") == "system":
                    txt_n = str(dt_n.get("text") or "").lower()
                    if any(k in txt_n for k in ("你撤回了一条消息", "撤回了一条消息", "recalled a message")):
                        return {
                            "confirmed": True,
                            "local_id": int(nrow["local_id"]),
                            "svr_id": clean_svr,
                        }
        except Exception:
            return None

        return None

    async def wait_for_revoke_confirm(
        self,
        thread_id: str,
        target_local_id: int,
        after_local_id: int,
        *,
        svr_id: str = "",
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        """Wait for WCDB confirmation that `target_local_id` / `svr_id` was recalled."""
        hit = self._query_revoke_confirm(thread_id, target_local_id, after_local_id, svr_id=svr_id)
        if hit is not None:
            return hit

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            waiter = asyncio.Event()
            self._wal_waiters.append(waiter)
            try:
                hit = self._query_revoke_confirm(thread_id, target_local_id, after_local_id, svr_id=svr_id)
                if hit is not None:
                    return hit
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=min(self.poll_interval, remaining))
                except TimeoutError:
                    pass
            finally:
                try:
                    self._wal_waiters.remove(waiter)
                except ValueError:
                    pass

    async def wait_for_outbound_moment(
        self,
        after_tid_u64: int,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any] | None:
        """Wait for a new self-authored Moment (`tid_u64 > after_tid_u64`) to land in `sns/sns.db`."""
        hit = self.sns.find_new_self_moment_after(after_tid_u64, self.self_wxid)
        if hit is not None:
            return hit

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            waiter = asyncio.Event()
            self._wal_waiters.append(waiter)
            try:
                hit = self.sns.find_new_self_moment_after(after_tid_u64, self.self_wxid)
                if hit is not None:
                    return hit
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=min(self.poll_interval, remaining))
                except TimeoutError:
                    pass
            finally:
                try:
                    self._wal_waiters.remove(waiter)
                except ValueError:
                    pass

    def inspect_voice_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any] | None:
        """Inspect a message row in `Msg_<md5(thread_id)>` for voice-to-text state and bubble offsets."""
        found = self._find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found

        target_local_id = 0
        clean_uid = (msg_uid or "").strip()
        if clean_uid:
            tail = clean_uid.rsplit(":", 1)[-1].strip()
            if tail.isdigit():
                target_local_id = int(tail)
        clean_svr = (svr_id or "").strip()

        try:
            cols = self._table_columns(db_rel, table_name)
            target_row: dict[str, Any] | None = None
            if target_local_id > 0:
                rows = self.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                    (target_local_id,),
                )
                if rows:
                    target_row = dict(rows[0])
            if target_row is None and clean_svr:
                svr_col = next((c for c in ("server_id", "svr_id", "MsgSvrID") if c in cols), None)
                if svr_col is not None:
                    rows = self.pool.query(
                        db_rel,
                        f'SELECT * FROM "{table_name}" WHERE CAST("{svr_col}" AS TEXT) = ? ORDER BY local_id DESC LIMIT 1',
                        (clean_svr,),
                    )
                    if rows:
                        target_row = dict(rows[0])
        except Exception:
            return None

        if target_row is None:
            return None

        type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
        raw_type = int(target_row.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0

        name_map = self._load_name2id_map(db_rel)
        parsed = parse_wcdb_message(
            dict(target_row),
            thread_id,
            self_wxid=self.self_wxid,
            sender_name_resolver=self._resolve_sender_name,
        )
        event_type = str(parsed.get("event_type") or "")
        data = parsed.get("data") or {}
        local_id = int(target_row["local_id"])
        resolved_svr = str(data.get("svr_id") or clean_svr or "")
        msg_type = str(data.get("msg_type") or "unknown")

        if raw_type != 34 or msg_type != "voice" or event_type != "message.created":
            return {
                "is_voice": False,
                "local_id": local_id,
                "svr_id": resolved_svr,
                "msg_type": msg_type,
            }

        is_outbound = self._is_row_outbound(target_row, cols, name_map) or bool(data.get("is_sender"))
        side_offset = 0
        total_offset = 0
        try:
            later_rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                (local_id,),
            )
            for lrow in later_rows:
                raw_t = int(lrow.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0
                if raw_t in (10000, 10002):
                    continue
                total_offset += 1
                if self._is_row_outbound(lrow, cols, name_map) == is_outbound:
                    side_offset += 1
        except Exception:
            pass

        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        dur_raw = float(media.get("duration_sec") or 0.0)
        duration_sec = max(1, int(round(dur_raw))) if dur_raw > 0 else 0

        packed_raw = target_row.get("packed_info_data", target_row.get("bytes_extra", target_row.get("BytesExtra")))
        tr = extract_voice_transcript(packed_raw)
        final_tr = tr if (tr and tr.get("status") in ("done", "failed")) else None

        return {
            "is_voice": True,
            "local_id": local_id,
            "svr_id": resolved_svr,
            "msg_type": "voice",
            "is_outbound": is_outbound,
            "side_offset": side_offset,
            "total_offset": total_offset,
            "duration_sec": duration_sec,
            "transcript": final_tr,
        }

    def _query_voice_transcript(self, thread_id: str, local_id: int) -> dict[str, str] | None:
        found = self._find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found
        try:
            rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                (int(local_id),),
            )
        except Exception:
            return None
        if not rows:
            return None
        row = dict(rows[0])
        packed_raw = row.get("packed_info_data", row.get("bytes_extra", row.get("BytesExtra")))
        tr = extract_voice_transcript(packed_raw)
        if tr and tr.get("status") in ("done", "failed"):
            return tr
        return None

    async def wait_for_voice_transcript(
        self,
        thread_id: str,
        local_id: int,
        *,
        timeout: float = 25.0,
    ) -> dict[str, str] | None:
        """Wait for WeChat 4.x to write a completed (`done` or `failed`) Field 5 transcript into WCDB."""
        hit = self._query_voice_transcript(thread_id, local_id)
        if hit is not None:
            return hit

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            waiter = asyncio.Event()
            self._wal_waiters.append(waiter)
            try:
                hit = self._query_voice_transcript(thread_id, local_id)
                if hit is not None:
                    return hit
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=min(self.poll_interval, remaining))
                except TimeoutError:
                    pass
            finally:
                try:
                    self._wal_waiters.remove(waiter)
                except ValueError:
                    pass

    def get_message_item(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any] | None:
        """Read and parse a single WCDB message row by `msg_uid` or `svr_id` (indexing local media if present)."""
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid or (not clean_uid and not clean_svr):
            return None

        found = self._find_thread_table(clean_tid)
        if found is None:
            return None
        db_rel, table_name = found

        target_local_id = 0
        if clean_uid:
            tail = clean_uid.rsplit(":", 1)[-1].strip()
            if tail.isdigit():
                target_local_id = int(tail)

        try:
            cols = self._table_columns(db_rel, table_name)
            target_row: dict[str, Any] | None = None
            if target_local_id > 0:
                rows = self.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                    (target_local_id,),
                )
                if rows:
                    target_row = dict(rows[0])
            if target_row is None and clean_svr:
                svr_col = next((c for c in ("server_id", "svr_id", "MsgSvrID") if c in cols), None)
                if svr_col is not None:
                    rows = self.pool.query(
                        db_rel,
                        f'SELECT * FROM "{table_name}" WHERE CAST("{svr_col}" AS TEXT) = ? ORDER BY local_id DESC LIMIT 1',
                        (clean_svr,),
                    )
                    if rows:
                        target_row = dict(rows[0])
        except Exception:
            return None

        if target_row is None:
            return None

        if not self._contacts_cache:
            self.get_contacts()

        name_map = self._load_name2id_map(db_rel)
        enriched_row = dict(target_row)
        if not enriched_row.get("sender_id") and enriched_row.get("real_sender_id") is not None:
            mapped_sender = name_map.get(f"id:{enriched_row['real_sender_id']}", "")
            if mapped_sender:
                enriched_row["sender_id"] = mapped_sender

        parsed = parse_wcdb_message(
            enriched_row,
            clean_tid,
            self_wxid=self.self_wxid,
            sender_name_resolver=self._resolve_sender_name,
        )
        data = dict(parsed.get("data") or {})
        media_hints = parsed.get("media_hints") or {}

        if data.get("msg_type") in _MEDIA_MSG_TYPES:
            self._enrich_sticker_cdn_meta(data, media_hints)
            full_path, thumb_path = self._locate_media_files(data, media_hints)
            media = dict(data.get("media") or {})
            media["available"] = full_path is not None
            media["has_thumb"] = thumb_path is not None
            if full_path is not None:
                try:
                    media["size"] = full_path.stat().st_size
                    if not self._is_dat_file(full_path):
                        with full_path.open("rb") as fh:
                            magic_mime = detect_media_mime(fh.read(16))
                        if magic_mime != "application/octet-stream":
                            media["mime"] = magic_mime
                except OSError:
                    pass
            elif data.get("msg_type") == "sticker" and not media.get("cdn_url"):
                emo = self.lookup_emoticon(str(media.get("md5") or ""))
                if emo:
                    cand_url = emo.get("cdn_url") or emo.get("thumb_url") or ""
                    if cand_url.startswith(("http://", "https://")):
                        media["cdn_url"] = cand_url
            data["media"] = media
            self._record_media_index(data, full_path, thumb_path)

        return data

    async def resolve_channels_media(
        self,
        msg_uid: str,
        index: int = 0,
        *,
        tier: str = "full",
    ) -> dict[str, Any] | None:
        """Resolve, download, and ISAAC-64-decrypt a `49/51` Video Channels media item."""
        uid_s = (msg_uid or "").strip()
        thread_id, sep, local_s = uid_s.rpartition(":")
        if not sep or not thread_id or not local_s.isdigit():
            return None

        msg_item = self.get_message_item(thread_id, msg_uid=uid_s)
        if not isinstance(msg_item, dict) or msg_item.get("msg_type") != "channels":
            return None

        ch = msg_item.get("channels")
        if not isinstance(ch, dict):
            return None
        media_items = ch.get("media_items")
        if not isinstance(media_items, list) or not (0 <= int(index) < len(media_items)):
            return None

        target = media_items[int(index)]
        if not isinstance(target, dict):
            return None

        norm_tier = "thumb" if tier == "thumb" else "full"
        is_video = str(target.get("kind") or "") == "video" and norm_tier == "full"
        if norm_tier == "thumb":
            raw_url = str(target.get("thumb_url") or target.get("url") or "").strip()
            token = str(target.get("thumb_token") or target.get("url_token") or "").strip()
            key = str(target.get("decode_key") or "").strip()
        else:
            raw_url = str(target.get("url") or target.get("thumb_url") or "").strip()
            token = str(target.get("url_token") or target.get("thumb_token") or "").strip()
            key = str(target.get("decode_key") or "").strip()

        if not raw_url:
            return None

        try:
            path, mime = await self.sns.resolve_cdn_media_file(
                cache_id=f"ch:{uid_s}:{int(index)}",
                raw_url=raw_url,
                token=token,
                key=key,
                is_video=is_video,
                variant=norm_tier,
                encrypted_hint=bool(key),
            )
        except SnsError as exc:
            logger.debug("Channels media resolve failed for %s[%s]: %s", uid_s, index, exc)
            return None

        ext = ".mp4" if "video" in mime else ".jpg"
        return {
            "msg_uid": uid_s,
            "index": int(index),
            "thread_id": thread_id,
            "local_id": int(local_s),
            "msg_type": "channels",
            "path": path,
            "filename": f"channels_{local_s}_{int(index)}{ext}",
            "mime": mime,
            "size": path.stat().st_size,
            "is_dat": False,
        }

    def inspect_target_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any] | None:
        """Inspect a message row in `Msg_<md5(thread_id)>` for UI bubble offset, side, and text/file hints."""
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid or (not clean_uid and not clean_svr):
            return None

        found = self._find_thread_table(clean_tid)
        if found is None:
            return None
        db_rel, table_name = found

        target_local_id = 0
        if clean_uid:
            tail = clean_uid.rsplit(":", 1)[-1].strip()
            if tail.isdigit():
                target_local_id = int(tail)

        try:
            cols = self._table_columns(db_rel, table_name)
            target_row: dict[str, Any] | None = None
            if target_local_id > 0:
                rows = self.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                    (target_local_id,),
                )
                if rows:
                    target_row = dict(rows[0])
            if target_row is None and clean_svr:
                svr_col = next((c for c in ("server_id", "svr_id", "MsgSvrID") if c in cols), None)
                if svr_col is not None:
                    rows = self.pool.query(
                        db_rel,
                        f'SELECT * FROM "{table_name}" WHERE CAST("{svr_col}" AS TEXT) = ? ORDER BY local_id DESC LIMIT 1',
                        (clean_svr,),
                    )
                    if rows:
                        target_row = dict(rows[0])
        except Exception:
            return None

        if target_row is None:
            return None

        name_map = self._load_name2id_map(db_rel)
        enriched = dict(target_row)
        if not enriched.get("sender_id") and enriched.get("real_sender_id") is not None:
            mapped = name_map.get(f"id:{enriched['real_sender_id']}", "")
            if mapped:
                enriched["sender_id"] = mapped

        parsed = parse_wcdb_message(
            enriched,
            clean_tid,
            self_wxid=self.self_wxid,
            sender_name_resolver=self._resolve_sender_name,
        )
        data = parsed.get("data") or {}
        local_id = int(target_row["local_id"])
        resolved_svr = str(data.get("svr_id") or clean_svr or "")
        msg_type = str(data.get("msg_type") or "unknown")
        is_outbound = self._is_row_outbound(target_row, cols, name_map) or bool(data.get("is_sender"))

        type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
        side_offset = 0
        total_offset = 0
        try:
            later_rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                (local_id,),
            )
            for lrow in later_rows:
                raw_t = int(lrow.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0
                if raw_t in (10000, 10002):
                    continue
                total_offset += 1
                if self._is_row_outbound(lrow, cols, name_map) == is_outbound:
                    side_offset += 1
        except Exception:
            pass

        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        return {
            "local_id": local_id,
            "svr_id": resolved_svr,
            "msg_uid": f"{clean_tid}:{local_id}",
            "msg_type": msg_type,
            "is_outbound": is_outbound,
            "sender_id": str(data.get("sender_id") or ""),
            "sender_name": str(data.get("sender_name") or ""),
            "text": str(data.get("text") or ""),
            "filename": str(media.get("filename") or ""),
            "side_offset": side_offset,
            "total_offset": total_offset,
        }

    def inspect_latest_incoming_message(self, thread_id: str) -> dict[str, Any] | None:
        """Find the most recent incoming (`is_outbound=False`) non-system message in `thread_id`."""
        clean_tid = (thread_id or "").strip()
        if not clean_tid:
            return None
        found = self._find_thread_table(clean_tid)
        if found is None:
            return None
        db_rel, table_name = found
        try:
            cols = self._table_columns(db_rel, table_name)
            type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
            rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" ORDER BY local_id DESC LIMIT 30',
            )
        except Exception:
            return None

        name_map = self._load_name2id_map(db_rel)
        for row in rows:
            raw_t = int(row.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0
            if raw_t in (10000, 10002):
                continue
            if not self._is_row_outbound(row, cols, name_map):
                lid = int(row["local_id"])
                return self.inspect_target_message(clean_tid, msg_uid=f"{clean_tid}:{lid}")
        return None

    async def wait_for_media_landing(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        timeout: float = 120.0,
    ) -> dict[str, Any] | None:
        """Poll without holding any UI lock until the full media file for `msg_uid`/`svr_id` lands on disk."""
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid and clean_uid and ":" in clean_uid:
            clean_tid = clean_uid.rpartition(":")[0]
        if not clean_tid:
            return None

        def _probe_once() -> dict[str, Any] | None:
            item = self.get_message_item(clean_tid, msg_uid=clean_uid, svr_id=clean_svr)
            if not isinstance(item, dict):
                return None
            resolved_uid = str(item.get("msg_uid") or clean_uid)
            if not resolved_uid:
                return None
            return self.resolve_media(resolved_uid, tier="full")

        hit = _probe_once()
        if hit is not None:
            return hit

        deadline = time.monotonic() + max(0.0, float(timeout))
        last_seen_size = -1
        while True:
            waiter = asyncio.Event()
            self._wal_waiters.append(waiter)
            try:
                hit = _probe_once()
                if hit is not None:
                    cur_size = int(hit.get("size") or 0)
                    if cur_size > 0 and (last_seen_size == cur_size or timeout <= 0.2):
                        return hit
                    if cur_size > 0:
                        last_seen_size = cur_size
                        await asyncio.sleep(min(0.06, max(0.01, deadline - time.monotonic())))
                        hit2 = _probe_once()
                        if hit2 is not None and int(hit2.get("size") or 0) == cur_size:
                            return hit2
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return _probe_once()
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=min(self.poll_interval, remaining))
                except TimeoutError:
                    pass
            finally:
                try:
                    self._wal_waiters.remove(waiter)
                except ValueError:
                    pass

    def _query_pat_after(self, thread_id: str, after_local_id: int) -> dict[str, Any] | None:
        found = self._find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found
        try:
            rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                (int(after_local_id),),
            )
        except Exception:
            return None
        for row in rows:
            parsed = parse_wcdb_message(
                dict(row),
                thread_id,
                self_wxid=self.self_wxid,
                sender_name_resolver=self._resolve_sender_name,
            )
            data = parsed.get("data") or {}
            txt = str(data.get("text") or "")
            if data.get("msg_type") == "pat" or ("拍了拍" in txt):
                lid = int(row["local_id"])
                svr_raw = row.get("server_id", row.get("svr_id", row.get("MsgSvrID", "")))
                svr_id = "" if svr_raw is None else str(svr_raw)
                return {
                    "confirmed": True,
                    "local_id": lid,
                    "svr_id": svr_id,
                    "msg_uid": f"{thread_id}:{lid}",
                    "text": txt,
                }
        return None

    async def wait_for_pat_confirm(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        timeout: float = 4.0,
    ) -> dict[str, Any] | None:
        """Wait for a new `<pat>` / `<patMsg>` (`msg_type == 'pat'`) row in `Msg_<md5(thread_id)>`."""
        hit = self._query_pat_after(thread_id, after_local_id)
        if hit is not None:
            return hit

        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            waiter = asyncio.Event()
            self._wal_waiters.append(waiter)
            try:
                hit = self._query_pat_after(thread_id, after_local_id)
                if hit is not None:
                    return hit
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=min(self.poll_interval, remaining))
                except TimeoutError:
                    pass
            finally:
                try:
                    self._wal_waiters.remove(waiter)
                except ValueError:
                    pass

    def find_friend_contact(self, wxid: str = "", *, nickname: str = "") -> dict[str, Any] | None:
        """Force-refresh `contact.db` and return the contact dict if `wxid` (or `nickname`) is now a friend."""
        self._refresh_contacts_if_needed(force=True)
        clean_wxid = (wxid or "").strip()
        if clean_wxid and not clean_wxid.startswith("v3_"):
            hit = self._contacts_cache.get(clean_wxid)
            if hit is not None and not hit.get("is_group") and not hit.get("is_official_account"):
                return hit
        clean_nick = (nickname or "").strip()
        if clean_nick:
            for c in self._contacts_cache.values():
                if c.get("is_group") or c.get("is_official_account"):
                    continue
                if c.get("nickname") == clean_nick or c.get("remark") == clean_nick:
                    return c
        return None

    async def wait_for_new_contact(
        self,
        wxid: str = "",
        *,
        nickname: str = "",
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        """Wait for a newly accepted friend to appear in `contact.db`."""
        hit = self.find_friend_contact(wxid, nickname=nickname)
        if hit is not None:
            return hit

        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            waiter = asyncio.Event()
            self._wal_waiters.append(waiter)
            try:
                hit = self.find_friend_contact(wxid, nickname=nickname)
                if hit is not None:
                    return hit
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=min(self.poll_interval, remaining))
                except TimeoutError:
                    pass
            finally:
                try:
                    self._wal_waiters.remove(waiter)
                except ValueError:
                    pass

