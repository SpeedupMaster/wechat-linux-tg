"""WAL/inotify `DBWatcher` orchestrator, incremental dirty-DB polling, and media landing backoff."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from wechat_box.channels_key_scanner import ChannelsStreamCandidate, scan_proc_for_channels_key
from wechat_box.dat_decrypt import V4_MAGIC_V1, V4_MAGIC_V2, detect_media_mime, sniff_dat_mime
from wechat_box.parser import parse_friend_request_xml, parse_wcdb_message
from wechat_box.sns import (
    ResolvedCdnMediaOverride,
    SnsError,
    SnsManager,
    build_sns_media_url,
    tid_to_u64,
    u64_to_signed64,
    verify_isaac64_seed,
)
from wechat_box.sns.isaac64 import verify_decrypted_mp4_header
from wechat_box.sqlcipher_pool import SQLCipherPool, decompress_wcdb_bytes, decompress_wcdb_field
from wechat_box.watcher.contacts_repo import ContactsRepository
from wechat_box.watcher.event_store import EventStore
from wechat_box.watcher.inspector import MessageInspector
from wechat_box.watcher.media_locator import (
    MediaFileLocator,
    _strip_variant_stem,
    classify_media_candidate,
    evaluate_landed_media_quality,
    is_likely_incomplete_stream_write,
    media_candidate_rank,
)

logger = logging.getLogger(__name__)

_IN_NONBLOCK = 0x800
_IN_CLOEXEC = 0x80000
_IN_MODIFY = 0x00000002
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_WATCH_MASK = _IN_MODIFY | _IN_CLOSE_WRITE | _IN_MOVED_TO | _IN_CREATE

_MEDIA_MSG_TYPES = frozenset({"image", "voice", "video", "file", "sticker"})
_RUNTIME_NEW_TABLE_HISTORY_GRACE_SEC = 5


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
        media_original_grace_s: float = 0.0,
        max_events: int = 20000,
        bootstrap_from_zero: bool = False,
        start_from_high_watermark: bool | None = None,
        wait_backoff_s: Sequence[float] | None = None,
        dat_xor_key: int | None = None,
        dat_aes_key: bytes | None = None,
        ensure_dat_aes_key_fn: Callable[[], bytes | None] | None = None,
        ensure_db_keys_fn: Callable[[], dict[str, str]] | None = None,
        self_wxid: str = "",
        self_nickname: str = "",
        started_at_unix: int | None = None,
        proc_root: Path = Path("/proc"),
        wechat_pid_fn: Callable[[], int | None] | None = None,
        channels_ui_key_recover_fn: Callable[..., Awaitable[str | None]] | None = None,
        moments_channels_ui_key_recover_fn: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self.pool = pool
        self.event_db_path = Path(event_db_path)
        self.media_root = Path(media_root) if media_root is not None else pool.db_storage_dir.parent
        self.poll_interval = max(0.05, float(poll_interval))
        self.media_wait_timeout = max(0.0, float(media_wait_timeout))
        self.media_original_grace_s = max(0.0, float(media_original_grace_s))
        self.max_events = max(100, int(max_events))
        if start_from_high_watermark is not None:
            self.bootstrap_from_zero = not bool(start_from_high_watermark)
        else:
            self.bootstrap_from_zero = bool(bootstrap_from_zero)
        self.start_from_high_watermark = not self.bootstrap_from_zero
        self.wait_backoff_s: tuple[float, ...] | None = (
            tuple(max(0.005, float(x)) for x in wait_backoff_s)
            if wait_backoff_s is not None and len(wait_backoff_s) > 0
            else None
        )
        self.dat_xor_key = dat_xor_key
        self.dat_aes_key = dat_aes_key
        self.ensure_dat_aes_key_fn = ensure_dat_aes_key_fn
        self.ensure_db_keys_fn = ensure_db_keys_fn
        self._last_dat_aes_probe_at: float = 0.0
        self._last_db_keys_probe_at: float = 0.0
        self._voice_cache_dir: Path = self.event_db_path.parent / "voice_cache"
        self._media_chat_id_cache: dict[tuple[str, str], int] = {}
        self._proc_root = Path(proc_root)
        self._wechat_pid_fn = wechat_pid_fn
        self._channels_ui_key_recover_fn = channels_ui_key_recover_fn
        self._moments_channels_ui_key_recover_fn = moments_channels_ui_key_recover_fn
        self._channels_decode_keys: OrderedDict[str, str] = OrderedDict()

        self.is_ready: bool = False
        self.self_wxid: str = self_wxid
        self.self_nickname: str = self_nickname

        self._poll_lock = threading.Lock()
        self._event_store = EventStore(self.event_db_path, max_events=self.max_events)
        self._db_lock = self._event_store.lock
        self._event_conn: sqlite3.Connection = self._event_store.conn

        self._media_locator = MediaFileLocator()
        self._contacts = ContactsRepository(
            self.pool,
            db_sig_fn=self._db_file_signature,
            emit_event_fn=self.emit_event,
            on_ready_fn=self._mark_ready,
            get_self_wxid_fn=lambda: self.self_wxid,
            set_self_wxid_fn=self._set_self_wxid,
            get_self_nickname_fn=lambda: self.self_nickname,
            set_self_nickname_fn=self._set_self_nickname,
        )
        self._inspector = MessageInspector(self)

        self._name2id_cache: dict[str, dict[str, str]] = {}
        self._table_cols_cache: dict[tuple[str, str], set[str]] = {}
        self._db_sigs: dict[str, tuple[int, int, int, int]] = {}
        self._tail_row_states: dict[tuple[str, str], dict[int, tuple[str, str, str]]] = {}
        self._started_at_unix: int = int(time.time()) if started_at_unix is None else int(started_at_unix)
        self._initial_watermark_done: bool = bool(self.bootstrap_from_zero)
        self._fmsg_initial_watermark_done: bool = bool(self.bootstrap_from_zero)
        self._pay_initial_watermark_done: bool = bool(self.bootstrap_from_zero)
        self._transfer_status_snapshot: dict[str, str] = {}
        self._red_packet_status_snapshot: dict[str, str] = {}
        self._pending_svr_ids: set[tuple[str, str]] = set()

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
            channels_key_provider_factory=self._make_moment_channels_key_provider,
        )

    # ------------------------------------------------------------------
    # Backward-compatible attribute bridges to ContactsRepository
    # ------------------------------------------------------------------

    @property
    def _contacts_cache(self) -> dict[str, dict[str, Any]]:
        return self._contacts.contacts_cache

    @_contacts_cache.setter
    def _contacts_cache(self, value: dict[str, dict[str, Any]]) -> None:
        self._contacts.contacts_cache = value

    @property
    def _session_unreads(self) -> dict[str, int]:
        return self._contacts.session_unreads

    @property
    def _session_timestamps(self) -> dict[str, int]:
        return self._contacts.session_timestamps

    @property
    def _session_mutes(self) -> dict[str, bool]:
        return self._contacts.session_mutes

    def _mark_ready(self) -> None:
        self.is_ready = True

    def _set_self_wxid(self, wxid: str) -> None:
        self.self_wxid = wxid

    def _set_self_nickname(self, nick: str) -> None:
        self.self_nickname = nick

    def set_channels_recovery_hooks(
        self,
        *,
        wechat_pid_fn: Callable[[], int | None] | None = None,
        ui_recover_fn: Callable[..., Awaitable[str | None]] | None = None,
        moments_ui_recover_fn: Callable[..., Awaitable[Any]] | None = None,
        proc_root: Path | None = None,
    ) -> None:
        """Configure zero-injection `/proc/<pid>/mem` and `UIQueue` hooks for missing Channels `decode_key`."""
        if wechat_pid_fn is not None:
            self._wechat_pid_fn = wechat_pid_fn
        if ui_recover_fn is not None:
            self._channels_ui_key_recover_fn = ui_recover_fn
        if moments_ui_recover_fn is not None:
            self._moments_channels_ui_key_recover_fn = moments_ui_recover_fn
        if proc_root is not None:
            self._proc_root = Path(proc_root)

    def set_media_root(self, media_root: Path, *, reset_account: bool = False) -> None:
        """Update `media_root` and optionally reset all per-account caches & state on account switch."""
        with self._poll_lock:
            self.media_root = Path(media_root)
            self._media_locator.invalidate()
            if reset_account:
                self.self_wxid = ""
                self.self_nickname = ""
                self._contacts.reset_account_state()
                self._tail_row_states.clear()
                self._name2id_cache.clear()
                self._table_cols_cache.clear()
                self._db_sigs.clear()
                self._last_fs_sig.clear()
                self._pending_svr_ids.clear()
                self._started_at_unix = int(time.time())
                self._initial_watermark_done = bool(self.bootstrap_from_zero)
                self._fmsg_initial_watermark_done = bool(self.bootstrap_from_zero)
                self._pay_initial_watermark_done = bool(self.bootstrap_from_zero)
                self._transfer_status_snapshot.clear()
                self._red_packet_status_snapshot.clear()
                self._channels_decode_keys.clear()
                self._media_chat_id_cache.clear()
                shutil.rmtree(self._voice_cache_dir, ignore_errors=True)
                self._inspector.clear_caches()
                self._event_store.reset_account_state()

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

    def shrink_memory(self) -> None:
        """Release idle SQLite page cache memory in `events.db`."""
        self._event_store.shrink_memory()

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
        self._event_store.close()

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
                changed = await asyncio.to_thread(self._detect_fs_changes)
                if changed or not self.is_ready:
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

    def _db_file_signature(self, db_rel: str) -> tuple[int, int, int, int] | None:
        """Return `(db_mtime_ns, db_size, wal_mtime_ns, wal_size)` for a DB relative to `db_storage_dir`."""
        db_path = self.pool.db_storage_dir / db_rel
        try:
            st = db_path.stat()
        except OSError:
            return None
        wal_path = Path(f"{db_path}-wal")
        try:
            wst = wal_path.stat()
            if wst.st_size > 0:
                return (st.st_mtime_ns, st.st_size, wst.st_mtime_ns, wst.st_size)
        except OSError:
            pass
        return (st.st_mtime_ns, st.st_size, 0, 0)

    # ------------------------------------------------------------------
    # Ring-buffer event store delegation
    # ------------------------------------------------------------------

    def emit_event(self, event_type: str, data: dict[str, Any]) -> int:
        """Persist an event into the SQLite ring buffer and wake SSE waiters."""
        event_id = self._event_store.insert_event(event_type, data)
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
        return self._event_store.get_events_after(after_id, limit=limit)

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
    # Message polling, dirty-DB skipping, flood guard & tail mutations
    # ------------------------------------------------------------------

    def _get_cursor(self, db_rel: str, table_name: str) -> int | None:
        return self._event_store.get_cursor(db_rel, table_name)

    def _set_cursor(self, db_rel: str, table_name: str, last_local_id: int) -> None:
        self._event_store.set_cursor(db_rel, table_name, last_local_id)

    def _list_message_dbs(self) -> list[str]:
        dbs = self.pool.list_databases()
        return [
            db
            for db in dbs
            if "message" in db.lower()
            and not db.lower().endswith("fts.db")
            and "resource" not in db.lower()
            and not Path(db).name.lower().startswith("media")
        ]

    def _list_media_dbs(self) -> list[str]:
        dbs = self.pool.list_databases()
        return [
            db
            for db in dbs
            if Path(db).name.lower().startswith("media") and not db.lower().endswith("fts.db")
        ]

    def _get_name2id_map(self, db_rel: str) -> dict[str, str]:
        cached = self._name2id_cache.get(db_rel)
        if cached is not None:
            return cached
        return self._load_name2id_map(db_rel)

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

        for wxid in self._contacts_cache:
            digest = hashlib.md5(wxid.encode("utf-8")).hexdigest().lower()
            md5_to_user.setdefault(f"msg_{digest}", wxid)

        self._name2id_cache[db_rel] = md5_to_user
        return md5_to_user

    def _table_columns(self, db_rel: str, table_name: str) -> set[str]:
        key = (db_rel, table_name)
        cached = self._table_cols_cache.get(key)
        if cached is not None:
            return cached
        rows = self.pool.query(db_rel, f'PRAGMA table_info("{table_name}")')
        cols = {str(r["name"]) for r in rows}
        if cols:
            self._table_cols_cache[key] = cols
        return cols

    def _resolve_sender_name(self, wxid: str) -> str:
        return self._contacts.resolve_sender_name(wxid)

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
        *,
        pending_media_out: list[tuple[dict[str, Any], dict[str, Any]]] | None = None,
    ) -> int:
        """Detect in-place WCDB row updates (`49/74 -> 49/6` file completion & in-place recall).

        Uses a lightweight `(local_id, local_type)` scan first and only runs `SELECT *` for a
        specific `local_id` when a `file_pending -> 49` or `-> 10000/10002` mutation occurred.
        """
        state_map = self._tail_row_states.get((db_rel, table_name))
        if not state_map or cursor <= 0:
            return 0
        try:
            cols = self._table_columns(db_rel, table_name)
            type_col = next((c for c in ("local_type", "type", "Type") if c in cols), None)
            if type_col is None:
                return 0
            svr_col = next((c for c in ("server_id", "svr_id", "MsgSvrID") if c in cols), None)
            svr_sel = f', "{svr_col}" AS _raw_svr' if svr_col is not None else ""
            tid_sel = ', "thread_id" AS _raw_tid' if (not thread_id and "thread_id" in cols) else ""
            light_rows = self.pool.query(
                db_rel,
                f'SELECT local_id, "{type_col}" AS _raw_type{svr_sel}{tid_sel} FROM "{table_name}" '
                "WHERE local_id <= ? ORDER BY local_id DESC LIMIT 16",
                (int(cursor),),
            )
        except Exception:
            return 0

        emitted = 0
        mutated_lids: list[tuple[int, bool, bool, str]] = []
        for lrow in reversed(light_rows):
            lid = int(lrow.get("local_id", 0))
            prev = state_map.get(lid)
            if prev is None:
                continue
            prev_ev, prev_mtype, prev_svr = prev
            raw_type = int(lrow.get("_raw_type") or 0)
            base_type = raw_type & 0xFFFFFFFF
            raw_svr_val = lrow.get("_raw_svr")
            curr_svr = "" if raw_svr_val is None else str(raw_svr_val).strip()

            check_file_upgrade = prev_mtype == "file_pending" and base_type == 49
            check_inplace_revoke = (
                base_type in (10000, 10002)
                and prev_ev != "message.revoked"
                and prev_mtype not in ("system", "pat")
            )
            if check_file_upgrade or check_inplace_revoke:
                mutated_lids.append((lid, check_file_upgrade, check_inplace_revoke, prev_svr))
            elif prev_svr in ("", "0") and curr_svr not in ("", "0"):
                eff_thread = str(lrow.get("_raw_tid") or "") or thread_id or table_name
                self._record_tail_state(db_rel, table_name, lid, prev_ev, prev_mtype, curr_svr)
                self.emit_event(
                    "message.updated",
                    {
                        "change": "svr_id_assigned",
                        "thread_id": eff_thread,
                        "local_id": lid,
                        "msg_uid": f"{eff_thread}:{lid}",
                        "svr_id": curr_svr,
                    },
                )
                emitted += 1

        if not mutated_lids:
            return emitted
        for lid, check_file_upgrade, check_inplace_revoke, prev_svr in mutated_lids:
            try:
                full_rows = self.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                    (lid,),
                )
            except Exception:
                continue
            if not full_rows:
                continue
            raw_row = full_rows[0]
            effective_thread = str(raw_row.get("thread_id") or "") or thread_id or table_name
            enriched = dict(raw_row)
            if not enriched.get("sender_id") and enriched.get("real_sender_id") is not None:
                rsid_key = f"id:{enriched['real_sender_id']}"
                mapped = name_map.get(rsid_key, "")
                if not mapped:
                    name_map = self._load_name2id_map(db_rel)
                    mapped = name_map.get(rsid_key, "")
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
                self._record_tail_state(
                    db_rel, table_name, lid, ev_type, "file", str(dt.get("svr_id") or prev_svr)
                )
                if self._handle_media_message(dt, m_hints, pending_media_out=pending_media_out):
                    emitted += 1
            elif check_inplace_revoke:
                if ev_type == "message.revoked":
                    rev_payload = dict(dt)
                    if not rev_payload.get("svr_id") and prev_svr:
                        rev_payload["svr_id"] = prev_svr
                    self._record_tail_state(
                        db_rel,
                        table_name,
                        lid,
                        "message.revoked",
                        "system",
                        str(rev_payload.get("svr_id") or ""),
                    )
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

    async def poll_once(self, *, force: bool = False) -> int:
        """Non-blocking poll offloading synchronous WCDB/FS work to a worker thread."""
        self._loop = asyncio.get_running_loop()
        emitted, pending_media = await asyncio.to_thread(self._poll_once_sync, force)
        for data, media_hints in pending_media:
            self._schedule_media_wait(data, media_hints)
        return emitted

    def _poll_once_sync(
        self,
        force: bool = False,
    ) -> tuple[int, list[tuple[dict[str, Any], dict[str, Any]]]]:
        """Synchronous scan of dirty WCDB shards, fmessage, session, and sns updates."""
        pending_media: list[tuple[dict[str, Any], dict[str, Any]]] = []
        with self._poll_lock:
            self._contacts.refresh_contacts_if_needed(force=force)
            self._contacts.infer_self_identity()
            msg_dbs = self._list_message_dbs()
            emitted = 0
            any_db_readable = False
            any_msg_db_readable = False
            incoming_ts_by_thread: dict[str, int] = {}

            for db_rel in msg_dbs:
                curr_sig = self._db_file_signature(db_rel)
                if not force and curr_sig is not None and self._db_sigs.get(db_rel) == curr_sig:
                    any_db_readable = True
                    any_msg_db_readable = True
                    continue

                try:
                    table_rows = self.pool.query(
                        db_rel,
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'",
                    )
                    any_db_readable = True
                    any_msg_db_readable = True
                except Exception as exc:
                    logger.debug("Skipping unreadable message DB %s: %s", db_rel, exc)
                    continue

                name_map = self._get_name2id_map(db_rel)
                name2id_reloaded = False

                for t_row in table_rows:
                    table_name = str(t_row["name"])
                    thread_id = name_map.get(table_name.lower(), "")
                    if not thread_id and not name2id_reloaded:
                        name_map = self._load_name2id_map(db_rel)
                        name2id_reloaded = True
                        thread_id = name_map.get(table_name.lower(), "")

                    cursor = self._get_cursor(db_rel, table_name)
                    is_runtime_new_table = False

                    if cursor is None:
                        if not self.bootstrap_from_zero and not self._initial_watermark_done:
                            max_rows = self.pool.query(
                                db_rel,
                                f'SELECT COALESCE(MAX(local_id), 0) AS max_id FROM "{table_name}"',
                            )
                            max_id = int(max_rows[0]["max_id"]) if max_rows else 0
                            self._set_cursor(db_rel, table_name, max_id)
                            self._seed_tail_window(db_rel, table_name, thread_id, name_map)
                            logger.info(
                                "DBWatcher table cursor initialized: db=%s table=%s phase=startup_high_watermark cursor=%d",
                                db_rel,
                                table_name,
                                max_id,
                            )
                            continue
                        cursor = 0
                        is_runtime_new_table = not self.bootstrap_from_zero
                        self._set_cursor(db_rel, table_name, 0)
                        logger.info(
                            "DBWatcher discovered new message table: db=%s table=%s phase=%s initial_cursor=0",
                            db_rel,
                            table_name,
                            "runtime_new_table" if is_runtime_new_table else "bootstrap_zero",
                        )
                    else:
                        emitted += self._check_tail_mutations(
                            db_rel,
                            table_name,
                            cursor,
                            thread_id,
                            name_map,
                            pending_media_out=pending_media,
                        )

                    new_rows = self.pool.query(
                        db_rel,
                        f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                        (cursor,),
                    )
                    if not new_rows:
                        if cursor > 0:
                            max_rows = self.pool.query(
                                db_rel,
                                f'SELECT COALESCE(MAX(local_id), 0) AS max_id FROM "{table_name}"',
                            )
                            max_id = int(max_rows[0]["max_id"]) if max_rows else 0
                            if max_id < cursor:
                                logger.warning(
                                    "DBWatcher cursor rollover detected (chat cleared or truncated): "
                                    "db=%s table=%s old_cursor=%d max_local_id=%d; resetting cursor to 0",
                                    db_rel,
                                    table_name,
                                    cursor,
                                    max_id,
                                )
                                cursor = 0
                                is_runtime_new_table = not self.bootstrap_from_zero
                                self._set_cursor(db_rel, table_name, 0)
                                if max_id <= 0:
                                    continue
                                new_rows = self.pool.query(
                                    db_rel,
                                    f'SELECT * FROM "{table_name}" WHERE local_id > 0 ORDER BY local_id ASC',
                                )
                                if not new_rows:
                                    continue
                            else:
                                continue
                        else:
                            continue

                    max_seen = cursor
                    table_emitted = 0
                    skipped_history = 0
                    skipped_dup = 0
                    history_cutoff_ts = self._started_at_unix - _RUNTIME_NEW_TABLE_HISTORY_GRACE_SEC

                    for raw_row in new_rows:
                        row_local_id = int(raw_row.get("local_id", 0))
                        if row_local_id > max_seen:
                            max_seen = row_local_id

                        effective_thread = (
                            str(raw_row.get("thread_id") or "")
                            or thread_id
                            or table_name
                        )
                        enriched_row = dict(raw_row)
                        if not enriched_row.get("sender_id") and enriched_row.get("real_sender_id") is not None:
                            rsid_key = f"id:{enriched_row['real_sender_id']}"
                            mapped_sender = name_map.get(rsid_key, "")
                            if not mapped_sender and not name2id_reloaded:
                                name_map = self._load_name2id_map(db_rel)
                                name2id_reloaded = True
                                mapped_sender = name_map.get(rsid_key, "")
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
                        row_svr_id = str(data.get("svr_id") or "").strip()
                        self._record_tail_state(
                            db_rel,
                            table_name,
                            row_local_id,
                            event_type,
                            str(data.get("msg_type") or ""),
                            row_svr_id,
                        )

                        if is_runtime_new_table:
                            raw_ctime = int(
                                data.get("create_time")
                                or raw_row.get("create_time")
                                or raw_row.get("CreateTime")
                                or 0
                            )
                            if raw_ctime > 10_000_000_000:
                                raw_ctime //= 1000
                            if 0 < raw_ctime < history_cutoff_ts:
                                skipped_history += 1
                                continue

                        if event_type == "message.ignored":
                            continue

                        if event_type == "friend_request.created":
                            if self._record_and_emit_friend_request(data):
                                emitted += 1
                                table_emitted += 1
                            continue

                        if event_type == "message.created":
                            if row_svr_id and row_svr_id != "0":
                                svr_pair = (effective_thread, row_svr_id)
                                if (
                                    svr_pair in self._pending_svr_ids
                                    or self._event_store.has_emitted_message_svr_id(effective_thread, row_svr_id)
                                ):
                                    skipped_dup += 1
                                    continue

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

                        if event_type == "message.created" and isinstance(data.get("quote"), dict):
                            self._enrich_quote_target_from_wcdb(db_rel, table_name, effective_thread, data)

                        if event_type == "message.created" and data.get("msg_type") in _MEDIA_MSG_TYPES:
                            self._enrich_sticker_cdn_meta(data, media_hints)
                            if row_svr_id and row_svr_id != "0":
                                self._pending_svr_ids.add((effective_thread, row_svr_id))
                            dispatched_now = self._handle_media_message(
                                data,
                                media_hints,
                                pending_media_out=pending_media,
                            )
                            if dispatched_now:
                                emitted += 1
                                table_emitted += 1
                        else:
                            if event_type == "message.created" and data.get("msg_type") == "chat_history":
                                self._contacts.enrich_chat_history_stickers(data.get("chat_history"))
                                self._inspector.enrich_chat_history_stickers_from_wcdb(data)
                                self._inspector.enrich_chat_history_links_from_wcdb(data)
                            self.emit_event(event_type, data)
                            emitted += 1
                            table_emitted += 1

                    self._set_cursor(db_rel, table_name, max_seen)
                    if is_runtime_new_table or skipped_dup > 0:
                        logger.info(
                            "DBWatcher message table scan complete: db=%s table=%s cursor=%d rows=%d emitted=%d skipped_history=%d skipped_dup=%d",
                            db_rel,
                            table_name,
                            max_seen,
                            len(new_rows),
                            table_emitted,
                            skipped_history,
                            skipped_dup,
                        )

                if curr_sig is not None:
                    self._db_sigs[db_rel] = curr_sig

            if any_msg_db_readable and not self._initial_watermark_done:
                self._initial_watermark_done = True

            emitted += self._poll_fmessage_table(force=force)

            pay_emitted, pay_readable = self._poll_payment_updates(force=force)
            emitted += pay_emitted
            any_db_readable = any_db_readable or pay_readable

            sess_emitted, sess_readable = self._contacts.poll_session_updates(
                incoming_ts_by_thread,
                force=force,
            )
            emitted += sess_emitted
            any_db_readable = any_db_readable or sess_readable

            sns_emitted, sns_readable = self._poll_sns_updates(force=force)
            emitted += sns_emitted
            any_db_readable = any_db_readable or sns_readable

            if any_db_readable or self._contacts_cache:
                self.is_ready = True

            self._event_store.run_maintenance(force=False)
            return emitted, pending_media

    def _record_and_emit_friend_request(self, data: dict[str, Any]) -> bool:
        if not self._event_store.record_friend_request(data):
            return False
        self.emit_event("friend_request.created", data)
        return True

    def get_friend_request(self, request_id: str) -> dict[str, Any] | None:
        return self._event_store.get_friend_request(request_id)

    def list_friend_requests(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return self._event_store.list_friend_requests(limit=limit)

    def _find_general_db(self) -> str | None:
        for db in self.pool.list_databases():
            if Path(db).name.lower() == "general.db":
                return db
        return None

    @staticmethod
    def _map_general_transfer_status(pay_sub_type: int) -> str:
        return {
            2: "expired",
            3: "accepted",
            4: "rejected",
            5: "accepted_delayed",
        }.get(int(pay_sub_type), "")

    @staticmethod
    def _map_general_red_packet_status(
        hb_status: int,
        receive_status: int,
        *,
        is_group: bool,
    ) -> str:
        received = int(receive_status) == 2
        st = int(hb_status)
        if st == 6 or (st == 5 and not received):
            return "expired"
        if st in (3, 5) and received:
            return "opened"
        if st == 4:
            return "opened" if (received or not is_group) else "all_opened"
        return ""

    def _poll_payment_updates(self, *, force: bool = False) -> tuple[int, bool]:
        """Poll Linux WeChat 4.x `general.db` (`transferTable` & `redEnvelopeTable`) for payment status transitions."""
        general_db = self._find_general_db()
        if not general_db:
            return 0, False
        sig_key = f"__pay__:{general_db}"
        curr_sig = self._db_file_signature(general_db)
        if not force and curr_sig is not None and self._db_sigs.get(sig_key) == curr_sig:
            return 0, True

        try:
            tables = {
                str(r["name"])
                for r in self.pool.query(general_db, "SELECT name FROM sqlite_master WHERE type='table'")
                if r.get("name")
            }
        except Exception as exc:
            logger.debug("Skipping unreadable general.db %s: %s", general_db, exc)
            return 0, False

        is_initial = not self._pay_initial_watermark_done
        emitted = 0

        if "transferTable" in tables:
            try:
                t_rows = self.pool.query(
                    general_db,
                    "SELECT transfer_id, message_server_id, second_message_server_id, "
                    "session_name, pay_sub_type, pay_payer FROM transferTable",
                )
            except Exception as exc:
                logger.debug("transferTable poll skipped on %s: %s", general_db, exc)
                t_rows = []
            for row in t_rows:
                tid = str(row.get("transfer_id") or "").strip()
                if not tid:
                    continue
                sub = int(row.get("pay_sub_type") or 0)
                status = self._map_general_transfer_status(sub)
                prev = self._transfer_status_snapshot.get(tid, "")
                self._transfer_status_snapshot[tid] = status
                if is_initial or not status or status == prev:
                    continue
                session = str(row.get("session_name") or "").strip()
                if not session:
                    continue
                svr_raw = int(row.get("message_server_id") or 0)
                svr2_raw = int(row.get("second_message_server_id") or 0)
                payer = str(row.get("pay_payer") or "").strip()
                self.emit_event(
                    "message.updated",
                    {
                        "change": "payment_status_changed",
                        "kind": "transfer",
                        "thread_id": session,
                        "transfer_id": tid,
                        "svr_id": str(svr_raw) if svr_raw > 0 else "",
                        "second_svr_id": str(svr2_raw) if svr2_raw > 0 else "",
                        "status": status,
                        "is_sender": bool(self.self_wxid and payer == self.self_wxid),
                    },
                )
                emitted += 1

        if "redEnvelopeTable" in tables:
            try:
                r_rows = self.pool.query(
                    general_db,
                    "SELECT message_server_id, session_name, sender_user_name, send_id, "
                    "hb_status, receive_status FROM redEnvelopeTable",
                )
            except Exception as exc:
                logger.debug("redEnvelopeTable poll skipped on %s: %s", general_db, exc)
                r_rows = []
            for row in r_rows:
                svr_raw = int(row.get("message_server_id") or 0)
                if svr_raw <= 0:
                    continue
                svr_str = str(svr_raw)
                session = str(row.get("session_name") or "").strip()
                is_group = session.endswith(("@chatroom", "@im.chatroom"))
                status = self._map_general_red_packet_status(
                    int(row.get("hb_status") or 0),
                    int(row.get("receive_status") or 0),
                    is_group=is_group,
                )
                prev = self._red_packet_status_snapshot.get(svr_str, "")
                self._red_packet_status_snapshot[svr_str] = status
                if is_initial or not status or status == prev:
                    continue
                if not session:
                    continue
                sender = str(row.get("sender_user_name") or "").strip()
                send_id = str(row.get("send_id") or "").strip()
                self.emit_event(
                    "message.updated",
                    {
                        "change": "payment_status_changed",
                        "kind": "red_packet",
                        "thread_id": session,
                        "svr_id": svr_str,
                        "send_id": send_id,
                        "status": status,
                        "is_sender": bool(self.self_wxid and sender == self.self_wxid),
                    },
                )
                emitted += 1

        self._pay_initial_watermark_done = True
        if curr_sig is not None:
            self._db_sigs[sig_key] = curr_sig
        return emitted, True

    def _poll_fmessage_table(self, *, force: bool = False) -> int:
        contact_db = self._contacts.find_contact_db()
        if not contact_db:
            return 0
        fmsg_sig_key = f"__fmsg__:{contact_db}"
        curr_sig = self._db_file_signature(contact_db)
        if not force and curr_sig is not None and self._db_sigs.get(fmsg_sig_key) == curr_sig:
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
        history_cutoff_ts = self._started_at_unix - _RUNTIME_NEW_TABLE_HISTORY_GRACE_SEC
        for tname in ("fmessage_msginfo", "FMessageMsgInfo"):
            if tname not in tables:
                continue
            cursor_key = f"__fmsg__:{tname}"
            cursor = self._get_cursor(contact_db, cursor_key)
            is_runtime_new_fmsg = False
            try:
                if cursor is None:
                    if not self.bootstrap_from_zero and not self._fmsg_initial_watermark_done:
                        max_rows = self.pool.query(
                            contact_db,
                            f'SELECT COALESCE(MAX(rowid), 0) AS max_id FROM "{tname}"',
                        )
                        max_id = int(max_rows[0]["max_id"]) if max_rows else 0
                        self._set_cursor(contact_db, cursor_key, max_id)
                        continue
                    cursor = 0
                    is_runtime_new_fmsg = not self.bootstrap_from_zero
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
                ctime = int(row.get("create_time", row.get("createTime", 0)) or 0)
                if ctime > 10_000_000_000:
                    ctime //= 1000
                if is_runtime_new_fmsg and 0 < ctime < history_cutoff_ts:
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

        self._fmsg_initial_watermark_done = True
        if curr_sig is not None:
            self._db_sigs[fmsg_sig_key] = curr_sig
        return emitted

    def _poll_sns_updates(self, *, force: bool = False) -> tuple[int, bool]:
        sns_db = self.sns.find_sns_db()
        if not sns_db:
            return 0, False

        curr_sig = self._db_file_signature(sns_db)
        if not force and curr_sig is not None and self._db_sigs.get(sns_db) == curr_sig:
            return 0, True

        emitted = 0
        readable = False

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

        if readable and curr_sig is not None:
            self._db_sigs[sns_db] = curr_sig

        return emitted, readable

    # ------------------------------------------------------------------
    # Media location, indexing, and async landing backoff
    # ------------------------------------------------------------------

    def _media_search_roots(self) -> list[Path]:
        account_root = self.pool.db_storage_dir.parent
        search_roots: list[Path] = []
        if self.media_root.is_dir():
            search_roots.append(self.media_root)
        for extra_name in ("emoticon", "CustomEmoticon", "FileStorage", "cache", "temp"):
            cand_dir = account_root / extra_name
            if (
                cand_dir.is_dir()
                and cand_dir not in search_roots
                and not cand_dir.is_relative_to(self.media_root)
            ):
                search_roots.append(cand_dir)
        return search_roots

    def _locate_media_files(
        self,
        data: dict[str, Any],
        media_hints: dict[str, Any],
        *,
        force_refresh: bool = False,
    ) -> tuple[Path | None, Path | None]:
        """Locate full and thumbnail local media files via explicit hints and `MediaFileLocator`."""
        full_path: Path | None = None
        full_rank = (-1, 0, 0)
        thumb_path: Path | None = None

        account_root = self.pool.db_storage_dir.parent

        for raw_hint in media_hints.get("paths", ()):
            p = Path(raw_hint)
            candidates = [p] if p.is_absolute() else [self.media_root / p, account_root / p]
            for cand in candidates:
                rank = media_candidate_rank(cand)
                if rank[0] < 0:
                    continue
                if rank[0] == 0:
                    if thumb_path is None:
                        thumb_path = cand
                elif full_path is None or rank > full_rank:
                    full_path = cand
                    full_rank = rank

        media_meta = data.get("media") or {}
        search_tokens: list[str] = []

        def _add_token(val: Any) -> None:
            tok = str(val or "").strip().lower()
            if tok and tok not in search_tokens:
                search_tokens.append(tok)

        _add_token(media_meta.get("md5"))
        _add_token(media_meta.get("raw_md5"))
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

        need_locator = bool(search_tokens) and (
            force_refresh
            or full_path is None
            or thumb_path is None
            or classify_media_candidate(full_path) != "hd"
        )
        if need_locator:
            roots = self._media_search_roots()
            full_path, thumb_path = self._media_locator.locate(
                roots,
                search_tokens,
                full_path=full_path,
                thumb_path=thumb_path,
                force_refresh=force_refresh,
            )

        if full_path is None and str(data.get("msg_type") or "").strip().lower() == "voice":
            full_path = self._locate_or_extract_voice_media(data)

        return full_path, thumb_path

    def _maybe_ensure_db_keys(self) -> bool:
        if self.ensure_db_keys_fn is None:
            return False
        now = time.monotonic()
        if (now - self._last_db_keys_probe_at) < 1.5:
            return False
        self._last_db_keys_probe_at = now
        try:
            recovered = self.ensure_db_keys_fn()
        except Exception as exc:
            logger.debug("On-demand SQLCipher key extraction failed: %s", exc)
            return False
        return bool(recovered)

    def _query_media_db(
        self,
        db_rel: str,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]:
        try:
            return self.pool.query(db_rel, sql, params)
        except KeyError:
            if self._maybe_ensure_db_keys():
                return self.pool.query(db_rel, sql, params)
            raise

    def _resolve_media_db_chat_id(self, db_rel: str, thread_id: str) -> int | None:
        if not thread_id:
            return None
        cache_key = (db_rel, thread_id)
        cached = self._media_chat_id_cache.get(cache_key)
        if cached is not None:
            return cached
        for col in ("user_name", "UsrName"):
            try:
                rows = self._query_media_db(
                    db_rel,
                    f'SELECT rowid FROM Name2Id WHERE "{col}" = ? LIMIT 1',
                    (thread_id,),
                )
            except Exception:
                continue
            if rows and rows[0].get("rowid") is not None:
                cid = int(rows[0]["rowid"])
                self._media_chat_id_cache[cache_key] = cid
                return cid
        return None

    @staticmethod
    def _build_svr_id_sql_candidates(svr_id: str) -> list[int | str]:
        clean = (svr_id or "").strip()
        if not clean or clean == "0":
            return []
        cands: list[int | str] = []

        def _add(v: int | str) -> None:
            if v not in cands:
                cands.append(v)

        is_int = (clean[0] == "-" and len(clean) > 1 and clean[1:].isdigit()) or clean.isdigit()
        if is_int:
            val = int(clean, 10)
            if (1 << 63) <= val < (1 << 64):
                s64 = u64_to_signed64(val)
                _add(s64)
                _add(str(s64))
            elif -(1 << 63) <= val < (1 << 63):
                _add(val)
            if -(1 << 63) <= val < 0:
                _add(str(tid_to_u64(val)))
        _add(clean)
        return cands

    def _enrich_quote_target_from_wcdb(
        self,
        db_rel: str,
        table_name: str,
        effective_thread: str,
        data: dict[str, Any],
    ) -> None:
        quote = data.get("quote")
        if not isinstance(quote, dict) or quote.get("msg_uid") or not effective_thread:
            return
        q_svr = str(quote.get("svr_id") or "").strip()
        cands = self._build_svr_id_sql_candidates(q_svr)
        if not cands:
            return
        try:
            cols = self._table_columns(db_rel, table_name)
            svr_col = next((c for c in ("server_id", "svr_id", "MsgSvrID") if c in cols), None)
            if svr_col is None:
                return
            ph = ", ".join("?" for _ in cands)
            rows = self.pool.query(
                db_rel,
                f'SELECT local_id FROM "{table_name}" WHERE "{svr_col}" IN ({ph}) ORDER BY local_id DESC LIMIT 1',
                tuple(cands),
            )
        except Exception:
            return
        if rows and rows[0].get("local_id") is not None:
            q_lid = int(rows[0]["local_id"])
            if q_lid > 0:
                quote["msg_uid"] = f"{effective_thread}:{q_lid}"

    @staticmethod
    def _reassemble_voice_rows(rows: list[dict[str, Any]], blob_col: str) -> bytes | None:
        if not rows:
            return None
        has_index = any("data_index" in r and r.get("data_index") is not None for r in rows)
        if not has_index or len(rows) == 1:
            best: bytes | None = None
            for row in rows:
                dec = decompress_wcdb_bytes(row.get(blob_col))
                if dec and (best is None or len(dec) > len(best)):
                    best = dec
            return best

        by_idx: OrderedDict[str, bytes] = OrderedDict()
        for pos, row in enumerate(rows):
            dec = decompress_wcdb_bytes(row.get(blob_col))
            if not dec:
                continue
            idx_key = str(row.get("data_index") if row.get("data_index") is not None else pos).strip()
            existing = by_idx.get(idx_key)
            if existing is None or len(dec) > len(existing):
                by_idx[idx_key] = dec

        if not by_idx:
            return None
        chunks = list(by_idx.values())
        if len(chunks) == 1:
            return chunks[0]
        # Concatenate multi-frame continuation chunks unless every row carries its own SILK header
        if all(c.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")) for c in chunks[1:]):
            return max(chunks, key=len)
        return b"".join(chunks)

    def _extract_voice_bytes_from_media_dbs(
        self,
        thread_id: str,
        local_id: int,
        svr_id: str,
    ) -> bytes | None:
        media_dbs = self._list_media_dbs()
        if not media_dbs:
            return None
        svr_cands = self._build_svr_id_sql_candidates(svr_id)

        for db_rel in media_dbs:
            try:
                tables = {
                    str(r["name"])
                    for r in self._query_media_db(
                        db_rel,
                        "SELECT name FROM sqlite_master WHERE type='table'",
                    )
                    if r.get("name")
                }
            except Exception as exc:
                logger.debug("Skipping unreadable media DB %s: %s", db_rel, exc)
                continue

            if "VoiceInfo" in tables:
                try:
                    cols = {
                        str(r["name"])
                        for r in self._query_media_db(db_rel, 'PRAGMA table_info("VoiceInfo")')
                        if r.get("name")
                    }
                except Exception:
                    cols = set()
                if "voice_data" in cols:
                    has_data_idx = "data_index" in cols
                    sel_cols = "voice_data, data_index" if has_data_idx else "voice_data"
                    order_sql = (
                        "ORDER BY CAST(COALESCE(data_index, '0') AS INTEGER) ASC, rowid ASC"
                        if has_data_idx
                        else "ORDER BY rowid ASC"
                    )
                    chat_id = (
                        self._resolve_media_db_chat_id(db_rel, thread_id)
                        if ("Name2Id" in tables and "chat_name_id" in cols)
                        else None
                    )

                    queries: list[tuple[str, tuple[Any, ...]]] = []
                    if svr_cands and "svr_id" in cols:
                        ph = ", ".join("?" for _ in svr_cands)
                        if chat_id is not None:
                            queries.append(
                                (
                                    f"SELECT {sel_cols} FROM VoiceInfo WHERE chat_name_id = ? AND svr_id IN ({ph}) {order_sql}",
                                    (chat_id, *svr_cands),
                                )
                            )
                        queries.append(
                            (
                                f"SELECT {sel_cols} FROM VoiceInfo WHERE svr_id IN ({ph}) {order_sql}",
                                tuple(svr_cands),
                            )
                        )
                    if chat_id is not None and local_id > 0 and "local_id" in cols:
                        queries.append(
                            (
                                f"SELECT {sel_cols} FROM VoiceInfo WHERE chat_name_id = ? AND local_id = ? {order_sql}",
                                (chat_id, int(local_id)),
                            )
                        )

                    for sql, q_params in queries:
                        try:
                            rows = self._query_media_db(db_rel, sql, q_params)
                        except Exception:
                            continue
                        assembled = self._reassemble_voice_rows(rows, "voice_data")
                        if assembled:
                            return assembled

            if "Media" in tables and svr_cands:
                ph = ", ".join("?" for _ in svr_cands)
                try:
                    rows = self._query_media_db(
                        db_rel,
                        f"SELECT Buf FROM Media WHERE Reserved0 IN ({ph}) ORDER BY rowid DESC LIMIT 1",
                        tuple(svr_cands),
                    )
                except Exception:
                    rows = []
                assembled = self._reassemble_voice_rows(rows, "Buf")
                if assembled:
                    return assembled

        return None

    def _prune_voice_cache(self, *, max_files: int = 512, keep_files: int = 384) -> None:
        try:
            entries = [
                (p.stat().st_mtime_ns, p)
                for p in self._voice_cache_dir.glob("voice_*.silk")
                if p.is_file()
            ]
        except OSError:
            return
        if len(entries) <= max_files:
            return
        entries.sort(key=lambda item: item[0])
        for _, old_p in entries[: max(0, len(entries) - keep_files)]:
            try:
                old_p.unlink(missing_ok=True)
            except OSError:
                pass

    def _locate_or_extract_voice_media(self, data: dict[str, Any]) -> Path | None:
        thread_id = str(data.get("thread_id") or "").strip()
        svr_id = str(data.get("svr_id") or "").strip()
        raw_lid = data.get("local_id")
        local_id = int(raw_lid) if isinstance(raw_lid, (int, float)) else 0
        if not thread_id and not svr_id and local_id <= 0:
            return None

        tid_hash = hashlib.md5(thread_id.encode("utf-8")).hexdigest()[:12] if thread_id else "unknown"
        tok = (
            re.sub(r"[^0-9A-Za-z_-]", "_", svr_id)
            if (svr_id and svr_id != "0")
            else f"lid_{local_id}"
        )
        cache_path = self._voice_cache_dir / f"voice_{tid_hash}_{tok}.silk"
        try:
            if cache_path.is_file() and cache_path.stat().st_size > 0:
                return cache_path
        except OSError:
            pass

        voice_bytes = self._extract_voice_bytes_from_media_dbs(thread_id, local_id, svr_id)
        if not voice_bytes:
            return None

        try:
            self._voice_cache_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".voice_",
                suffix=".tmp",
                dir=str(self._voice_cache_dir),
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(voice_bytes)
                os.replace(tmp_path, cache_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            self._prune_voice_cache()
            return cache_path
        except OSError as exc:
            logger.warning("Failed to materialize voice SILK cache %s: %s", cache_path, exc)
            return None

    def _is_dat_file(self, path: Path) -> bool:
        if path.suffix.lower() == ".dat":
            return True
        try:
            with path.open("rb") as fh:
                head = fh.read(16)
            return head[:6] in (V4_MAGIC_V1, V4_MAGIC_V2)
        except OSError:
            return False

    def _sniff_media_mime(self, path: Path | None) -> str:
        if path is None:
            return ""
        try:
            if self._is_dat_file(path):
                self._maybe_ensure_dat_aes_key(path)
                return sniff_dat_mime(path, xor_key=self.dat_xor_key, aes_key=self.dat_aes_key)
            with path.open("rb") as fh:
                return detect_media_mime(fh.read(16))
        except OSError:
            return ""

    def _record_media_index(
        self,
        data: dict[str, Any],
        full_path: Path | None,
        thumb_path: Path | None,
    ) -> None:
        target = full_path or thumb_path
        is_dat = 1 if (target is not None and self._is_dat_file(target)) else 0
        self._event_store.record_media_index(data, full_path, thumb_path, is_dat=is_dat)

    def _finalize_media_event(
        self,
        data: dict[str, Any],
        full_path: Path | None,
        thumb_path: Path | None,
    ) -> None:
        media = dict(data.get("media") or {})
        msg_type = str(data.get("msg_type") or "")
        detected_mime = self._sniff_media_mime(full_path) if (full_path is not None and msg_type == "image") else ""
        quality, is_original, declared_size, local_size = evaluate_landed_media_quality(
            full_path,
            thumb_path,
            msg_type=msg_type,
            media_meta=media,
            detected_mime=detected_mime,
        )
        media["available"] = full_path is not None
        media["has_thumb"] = thumb_path is not None
        media["declared_size"] = declared_size
        media["local_size"] = local_size
        media["quality"] = quality
        media["is_original"] = is_original
        if full_path is not None:
            media["size"] = local_size
            try:
                if not self._is_dat_file(full_path):
                    with full_path.open("rb") as fh:
                        magic_mime = detect_media_mime(fh.read(16))
                    if magic_mime != "application/octet-stream":
                        media["mime"] = magic_mime
                    elif msg_type == "sticker":
                        media["mime"] = "application/octet-stream"
                        media["is_original"] = False
                        if media.get("quality") == "original":
                            media["quality"] = "preview"
            except OSError:
                pass
        data["media"] = media
        if msg_type == "sticker":
            self._enrich_sticker_cdn_meta(data, {"md5": media.get("md5") or ""})
        self._record_media_index(data, full_path, thumb_path)
        try:
            self.emit_event("message.created", data)
        finally:
            tid_s = str(data.get("thread_id") or "").strip()
            svr_s = str(data.get("svr_id") or "").strip()
            if tid_s and svr_s:
                self._pending_svr_ids.discard((tid_s, svr_s))

    def _schedule_media_wait(self, data: dict[str, Any], media_hints: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            self._finalize_media_event(data, None, None)
            return
        task = loop.create_task(
            self._wait_for_media_and_emit(data, media_hints),
            name=f"media-wait-{data['msg_uid']}",
        )
        self._pending_media_tasks.add(task)
        task.add_done_callback(self._pending_media_tasks.discard)

    def _is_confirmed_original_image(
        self,
        data: dict[str, Any],
        full_path: Path | None,
        thumb_path: Path | None,
    ) -> bool:
        _, is_original, _, _ = evaluate_landed_media_quality(
            full_path,
            thumb_path,
            msg_type="image",
            media_meta=data.get("media") or {},
            detected_mime=self._sniff_media_mime(full_path),
        )
        return bool(is_original)

    def _is_partial_file_or_video(self, data: dict[str, Any], full_path: Path | None) -> bool:
        if full_path is None:
            return False
        msg_type = str(data.get("msg_type") or "").strip().lower()
        if msg_type not in {"file", "video"}:
            return False
        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        decl = int(media.get("declared_size") or media.get("size") or 0)
        try:
            loc = int(full_path.stat().st_size)
        except OSError:
            return False
        return is_likely_incomplete_stream_write(loc, decl, msg_type=msg_type)

    def _handle_media_message(
        self,
        data: dict[str, Any],
        media_hints: dict[str, Any],
        *,
        pending_media_out: list[tuple[dict[str, Any], dict[str, Any]]] | None = None,
    ) -> bool:
        msg_type = str(data.get("msg_type") or "").strip().lower()
        full_path, thumb_path = self._locate_media_files(data, media_hints)
        has_non_preview = full_path is not None and classify_media_candidate(full_path) != "preview"
        want_original_grace = (
            msg_type == "image"
            and self.media_original_grace_s > 0
            and has_non_preview
            and not self._is_confirmed_original_image(data, full_path, thumb_path)
        )
        want_flush_wait = (
            self.media_wait_timeout > 0
            and has_non_preview
            and self._is_partial_file_or_video(data, full_path)
        )
        if (has_non_preview and not want_original_grace and not want_flush_wait) or (
            not has_non_preview and self.media_wait_timeout <= 0
        ):
            self._finalize_media_event(data, full_path, thumb_path)
            return True

        if pending_media_out is not None:
            pending_media_out.append((data, media_hints))
            return False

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
        msg_type = str(data.get("msg_type") or "").strip().lower()
        use_original_grace = msg_type == "image" and self.media_original_grace_s > 0
        eff_wait_timeout = (
            max(self.media_wait_timeout, 5.0)
            if (msg_type == "voice" and self.media_wait_timeout >= 1.0)
            else self.media_wait_timeout
        )
        base_deadline = time.monotonic() + eff_wait_timeout
        first_attach_at: float | None = None
        last_confirmed_sig: tuple[Path, int] | None = None
        partial_last_sz: int = -1
        partial_stable_since: float | None = None
        delay = 0.05
        full_path: Path | None = None
        thumb_path: Path | None = None

        while True:
            full_path, thumb_path = await asyncio.to_thread(
                self._locate_media_files,
                data,
                media_hints,
                force_refresh=True,
            )
            now = time.monotonic()
            if full_path is not None and classify_media_candidate(full_path) != "preview":
                if not use_original_grace:
                    if not self._is_partial_file_or_video(data, full_path):
                        break
                    try:
                        cur_partial_sz = int(full_path.stat().st_size)
                    except OSError:
                        cur_partial_sz = 0
                    if cur_partial_sz != partial_last_sz:
                        partial_last_sz = cur_partial_sz
                        partial_stable_since = now
                        delay = 0.05
                    elif partial_stable_since is not None and (now - partial_stable_since) >= 0.65:
                        break
                    active_deadline = base_deadline
                    remaining = active_deadline - now
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(delay, remaining))
                    delay = min(delay * 1.4, 0.20)
                    continue
                if self._is_confirmed_original_image(data, full_path, thumb_path):
                    try:
                        cur_sz = int(full_path.stat().st_size)
                    except OSError:
                        cur_sz = 0
                    cur_sig = (full_path, cur_sz)
                    if cur_sz > 0 and last_confirmed_sig == cur_sig:
                        break
                    last_confirmed_sig = cur_sig if cur_sz > 0 else None
                    await asyncio.sleep(0.025)
                    continue
                last_confirmed_sig = None
                if first_attach_at is None:
                    first_attach_at = now
                    delay = 0.05
                active_deadline = first_attach_at + self.media_original_grace_s
            else:
                last_confirmed_sig = None
                active_deadline = base_deadline

            remaining = active_deadline - now
            if remaining <= 0:
                break
            await asyncio.sleep(min(delay, remaining))
            max_step = 0.25 if first_attach_at is not None else 0.4
            delay = min(delay * 1.6, max_step)

        if str(data.get("svr_id") or "").strip() in ("", "0"):
            tid_q = str(data.get("thread_id") or "").strip()
            raw_lid_q = data.get("local_id")
            lid_q = int(raw_lid_q) if isinstance(raw_lid_q, (int, float)) else 0
            if tid_q and lid_q > 0:
                fresh_svr = await asyncio.to_thread(self.query_outbound_server_id, tid_q, lid_q)
                if isinstance(fresh_svr, str) and fresh_svr.strip() not in ("", "0"):
                    data["svr_id"] = fresh_svr.strip()

        self._finalize_media_event(data, full_path, thumb_path)

    # ------------------------------------------------------------------
    # Media resolution (`resolve_media`, `resolve_history_item_media`, `resolve_channels_media`)
    # ------------------------------------------------------------------

    def resolve_media(self, msg_uid: str, tier: str = "full") -> dict[str, Any] | None:
        """Resolve local file metadata for `GET /v1/media/{msg_uid}?tier=thumb|full`."""
        row = self._event_store.get_media_index_row(msg_uid)
        if row is None and ":" in (msg_uid or ""):
            tid_guess = msg_uid.rpartition(":")[0].strip()
            if tid_guess:
                self.get_message_item(tid_guess, msg_uid=msg_uid, force_refresh=True)
                row = self._event_store.get_media_index_row(msg_uid)
        if row is None:
            return None

        thread_id, local_id, msg_type, full_s, thumb_s, filename, mime, is_dat, meta_json = row
        if tier == "full" and (not full_s or not Path(full_s).is_file()):
            # Re-probe disk in case WeChat landed `msg/attach/.../<id>.dat` after the initial 3s event window
            self.get_message_item(str(thread_id), msg_uid=msg_uid, force_refresh=True)
            refreshed = self._event_store.get_media_index_row(msg_uid)
            if refreshed is not None:
                thread_id, local_id, msg_type, full_s, thumb_s, filename, mime, is_dat, meta_json = refreshed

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
        meta_dict = json.loads(meta_json) if meta_json else {}
        full_p = Path(full_s) if full_s and Path(full_s).is_file() else None
        thumb_p = Path(thumb_s) if thumb_s and Path(thumb_s).is_file() else None
        detected_mime = (
            self._sniff_media_mime(full_p)
            if (tier != "thumb" and full_p is not None and str(msg_type or "").lower() == "image")
            else ""
        )
        quality, is_original, declared_size, local_size = evaluate_landed_media_quality(
            full_p if tier != "thumb" else None,
            thumb_p,
            msg_type=str(msg_type or ""),
            media_meta=meta_dict,
            detected_mime=detected_mime,
        )
        file_size = path.stat().st_size
        return {
            "msg_uid": msg_uid,
            "thread_id": thread_id,
            "local_id": int(local_id),
            "msg_type": msg_type,
            "path": path,
            "filename": filename or path.name,
            "mime": resolved_mime,
            "size": file_size,
            "declared_size": declared_size,
            "local_size": local_size if tier != "thumb" else file_size,
            "quality": "thumb" if tier == "thumb" and path == thumb_p else quality,
            "is_original": False if (tier == "thumb" and path == thumb_p) else is_original,
            "is_dat": actual_is_dat,
            "xor_key": self.dat_xor_key,
            "aes_key": self.dat_aes_key,
            "meta": meta_dict,
        }

    def _maybe_ensure_dat_aes_key(self, path: Path) -> None:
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

    def has_local_history_link_thumb(
        self,
        thread_id: str,
        entry: dict[str, Any],
    ) -> bool:
        """Fast non-recursive check for a locally cached `Rec/` or explicit thumbnail for a `49/19` link item."""
        account_root = self.pool.db_storage_dir.parent
        allowed_roots: list[Path] = []
        for root_cand in (self.media_root, account_root):
            try:
                allowed_roots.append(root_cand.resolve())
            except OSError:
                continue

        def _valid_file(p: Path) -> bool:
            try:
                rp = p.resolve()
                return rp.is_file() and rp.stat().st_size > 0 and any(rp.is_relative_to(ar) for ar in allowed_roots)
            except OSError:
                return False

        raw_tpath = str(entry.get("thumb_path") or "").strip()
        if raw_tpath:
            tp = Path(raw_tpath)
            for c in ([tp] if tp.is_absolute() else [self.media_root / tp, account_root / tp]):
                if _valid_file(c):
                    return True

        data_id = str(entry.get("data_id") or "").strip().lower()
        thumb_md5 = str(entry.get("thumb_md5") or "").strip().lower()
        if not data_id and not thumb_md5:
            return False

        thread_md5 = hashlib.md5(thread_id.encode("utf-8")).hexdigest().lower()
        data_id_re = re.compile(rf"(?:^|[_.-]){re.escape(data_id)}(?:$|[_.-])") if data_id else None
        for base_cand in (
            self.media_root / "attach" / thread_md5,
            account_root / "msg" / "attach" / thread_md5,
            self.media_root / thread_md5,
        ):
            if not base_cand.is_dir():
                continue
            for rec_dir in base_cand.rglob("*"):
                if not rec_dir.is_dir() or rec_dir.name.lower() != "rec":
                    continue
                for cand in rec_dir.rglob("*"):
                    if cand.suffix.lower() in (".db", ".db-wal", ".db-shm", ".sqlite", ".json"):
                        continue
                    name_low = cand.name.lower()
                    stem_low = cand.stem.lower()
                    hit = bool(
                        (thumb_md5 and thumb_md5 in name_low)
                        or (
                            data_id
                            and (
                                stem_low in (data_id, f"{data_id}_t", f"{data_id}_thumb")
                                or name_low.startswith((f"{data_id}.", f"{data_id}_t.", f"{data_id}_thumb."))
                                or data_id in _strip_variant_stem(stem_low)
                                or (data_id_re is not None and data_id_re.search(stem_low) is not None)
                            )
                        )
                    )
                    if hit and _valid_file(cand):
                        return True
        return False

    def resolve_history_item_media(
        self,
        msg_uid: str,
        item_id: str,
        tier: str = "full",
    ) -> dict[str, Any] | None:
        """Resolve local disk attachment (`Rec/` or indexed MD5 cache) for a `49/19` chat-history sub-item."""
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
        if item_type not in {"image", "video", "file", "sticker", "video_channel", "link"}:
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
        full_rank: tuple[int, int, int] = media_candidate_rank(full_path) if full_path is not None else (-1, 0, 0)
        data_id_boundary_re = (
            re.compile(rf"(?:^|[_.-]){re.escape(data_id)}(?:$|[_.-])") if data_id else None
        )

        def _classify_candidate(cand: Path, *, in_msg_rec: bool = False) -> None:
            nonlocal full_path, full_rank, thumb_path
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
                or stem_low.endswith(("_t", "_thumb"))
                or "_t." in name_low
                or "thumb" in name_low
                or "t" in parts_low
            )
            matched = False
            if data_id and (
                stem_low in (data_id, f"{data_id}_t", f"{data_id}_h", f"{data_id}_hd", f"{data_id}_b", f"{data_id}_thumb")
                or name_low.startswith(
                    (
                        f"{data_id}.",
                        f"{data_id}_t.",
                        f"{data_id}_h.",
                        f"{data_id}_hd.",
                        f"{data_id}_b.",
                        f"{data_id}_thumb.",
                    )
                )
                or data_id in _strip_variant_stem(stem_low)
                or (data_id_boundary_re is not None and data_id_boundary_re.search(stem_low) is not None)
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
                cand_rank = media_candidate_rank(valid)
                if full_path is None or cand_rank > full_rank:
                    full_path = valid
                    full_rank = cand_rank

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

            packed_dirs: list[Path] = []
            for raw_pp in msg_item.get("_packed_paths") or ():
                pp = Path(str(raw_pp).strip())
                for cand_pp in ([pp] if pp.is_absolute() else [self.media_root / pp, account_root / pp]):
                    try:
                        rp = cand_pp.resolve()
                        check_d = rp if rp.is_dir() else (rp.parent if rp.parent.is_dir() else None)
                        if (
                            check_d is not None
                            and any(check_d.is_relative_to(ar) for ar in allowed_roots)
                            and check_d not in packed_dirs
                        ):
                            packed_dirs.append(check_d)
                    except OSError:
                        continue

            for pdir in packed_dirs:
                for cand in pdir.rglob("*"):
                    _classify_candidate(cand, in_msg_rec=True)

            for abase in attach_bases:
                if full_path is not None and thumb_path is not None:
                    break
                rec_dirs = [
                    d
                    for d in abase.rglob("*")
                    if d.is_dir() and d.name.lower() == "rec"
                ]
                for rec_dir in rec_dirs:
                    prioritized_dirs: list[tuple[Path, bool]] = []
                    seen_pdirs: set[Path] = set()
                    for tok in (local_s, svr_id):
                        if tok and (rec_dir / tok).is_dir():
                            sub_d = rec_dir / tok
                            seen_pdirs.add(sub_d)
                            prioritized_dirs.append((sub_d, True))
                    if local_s:
                        try:
                            for child_d in sorted(rec_dir.iterdir()):
                                if (
                                    child_d.is_dir()
                                    and child_d not in seen_pdirs
                                    and child_d.name.startswith(f"{local_s}_")
                                ):
                                    seen_pdirs.add(child_d)
                                    prioritized_dirs.append((child_d, True))
                        except OSError:
                            pass
                    prioritized_dirs.append((rec_dir, False))
                    for sub_root, is_exact_msg in prioritized_dirs:
                        for cand in sub_root.rglob("*"):
                            _classify_candidate(cand, in_msg_rec=is_exact_msg)
                    if full_path is not None and thumb_path is not None:
                        break

        # 3. Indexed `media_index` lookup, WCDB source-row `packed_info_data` resolution, & `MediaFileLocator`
        if full_path is None or thumb_path is None:
            for m_tok, is_thumb_only in ((md5, False), (thumb_md5, True)):
                if not m_tok:
                    continue
                for f_s, t_s in self._event_store.lookup_media_by_md5(m_tok, limit=5):
                    if not is_thumb_only and full_path is None and f_s:
                        valid_f = _confined_nonempty(Path(f_s))
                        if valid_f is not None:
                            full_path = valid_f
                            full_rank = media_candidate_rank(valid_f)
                    if thumb_path is None and (t_s or (is_thumb_only and f_s)):
                        valid_t = _confined_nonempty(Path(t_s or f_s))  # type: ignore[arg-type]
                        if valid_t is not None:
                            thumb_path = valid_t

            need_wcdb_source = (
                (full_path is None or (tier == "thumb" and thumb_path is None))
                and item_type in {"image", "video", "file", "sticker"}
                and bool(
                    from_svr_id
                    or target.get("timestamp")
                    or str(target.get("time") or "").strip()
                    or (item_type == "sticker" and md5)
                )
            )
            extra_md5s: list[str] = []
            if need_wcdb_source:
                cand_threads, sender_id = self._inspector.collect_history_candidate_threads(
                    thread_id,
                    ch,
                    target,
                )

                src_hit = self._inspector.find_history_source_message(
                    candidate_threads=cand_threads,
                    item_type=item_type,
                    from_svr_id=from_svr_id,
                    timestamp=int(target.get("timestamp") or 0),
                    raw_time=str(target.get("time") or ""),
                    anchor_ts=int(msg_item.get("create_time") or 0),
                    md5=md5,
                    size=int(target.get("size") or 0),
                    expected_sender_id=sender_id,
                )
                if src_hit is not None:
                    src_tid, src_lid = src_hit
                    src_uid = f"{src_tid}:{src_lid}"
                    src_item = self.get_message_item(src_tid, msg_uid=src_uid, force_refresh=True)
                    if isinstance(src_item, dict) and isinstance(src_item.get("media"), dict):
                        for mk in ("md5", "extern_md5"):
                            sm = str(src_item["media"].get(mk) or "").strip().lower()
                            if sm and sm != md5 and sm not in extra_md5s:
                                extra_md5s.append(sm)
                    idx_row = self._event_store.get_media_index_row(src_uid)
                    if idx_row is not None:
                        _rtid, _rlid, _rmtype, src_full_s, src_thumb_s, *_rest = idx_row
                        if full_path is None and src_full_s:
                            valid_sf = _confined_nonempty(Path(src_full_s))
                            if valid_sf is not None:
                                full_path = valid_sf
                                full_rank = media_candidate_rank(valid_sf)
                        if thumb_path is None and src_thumb_s:
                            valid_st = _confined_nonempty(Path(src_thumb_s))
                            if valid_st is not None:
                                thumb_path = valid_st

            locator_tokens = [
                tok
                for tok in (md5, *extra_md5s, thumb_md5, data_id if len(data_id) >= 6 else "")
                if tok
            ]
            if (full_path is None or thumb_path is None) and locator_tokens:
                roots = self._media_search_roots()
                loc_full, loc_thumb = self._media_locator.locate(
                    roots,
                    locator_tokens,
                    full_path=full_path,
                    thumb_path=thumb_path,
                )
                if full_path is None and loc_full is not None:
                    full_path = _confined_nonempty(loc_full)
                if thumb_path is None and loc_thumb is not None:
                    thumb_path = _confined_nonempty(loc_thumb)

        if tier == "thumb":
            chosen = thumb_path or (full_path if item_type in {"image", "sticker", "link"} else None)
        else:
            chosen = full_path or (thumb_path if item_type == "sticker" else None)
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

    def _build_channels_key_provider(
        self,
        *,
        cache_keys: Sequence[str],
        raw_url: str,
        item_md5: str = "",
        object_id: str = "",
        object_nonce_id: str = "",
        title: str = "",
        author: str = "",
        is_video: bool = True,
        file_size: int = 0,
        width: int = 0,
        height: int = 0,
        duration_sec: float = 0.0,
        ui_recover_coro: Callable[[Callable[..., Any]], Awaitable[Any]] | None = None,
        log_label: str = "",
    ) -> Callable[[bytes], Awaitable[str | bytes | ResolvedCdnMediaOverride | None]]:
        """Build an async `key_provider(enc_head)` shared by chat `49/51` and Moments `finderFeed` Channels videos."""

        def _remember_key(recovered_key: str) -> None:
            for ck in cache_keys:
                self._channels_decode_keys[ck] = recovered_key
                self._channels_decode_keys.move_to_end(ck)
            while len(self._channels_decode_keys) > 256:
                self._channels_decode_keys.popitem(last=False)

        async def _provide_key(enc_head: bytes) -> str | bytes | ResolvedCdnMediaOverride | None:
            running_loop = asyncio.get_running_loop()
            if enc_head:
                for ck in cache_keys:
                    cached_k = self._channels_decode_keys.get(ck)
                    if cached_k and verify_isaac64_seed(enc_head, cached_k, is_video=is_video):
                        self._channels_decode_keys.move_to_end(ck)
                        return cached_k

            last_scan_stats: dict[str, Any] = {}
            probed_stream_heads: dict[str, bytes | None] = {}
            pre_click_unanchored_urls: set[str] = set()

            def _make_stream_verifier(
                *, post_click: bool
            ) -> Callable[[ChannelsStreamCandidate, tuple[int, ...]], ResolvedCdnMediaOverride | None]:
                def _verify_candidate(
                    cand: ChannelsStreamCandidate,
                    shared_tagged_seeds: tuple[int, ...],
                ) -> ResolvedCdnMediaOverride | None:
                    full_cand_url = build_sns_media_url(
                        cand.raw_url,
                        token=cand.token,
                        is_video=is_video,
                        variant="full",
                    )
                    if not full_cand_url:
                        return None
                    if not cand.matched_feed_anchor:
                        if not post_click:
                            pre_click_unanchored_urls.add(full_cand_url)
                            return None
                        if full_cand_url in pre_click_unanchored_urls:
                            return None

                    if full_cand_url in probed_stream_heads:
                        cand_head = probed_stream_heads[full_cand_url]
                    else:
                        try:
                            fut = asyncio.run_coroutine_threadsafe(
                                self.sns.fetch_cdn_range_head(
                                    raw_url=cand.raw_url,
                                    token=cand.token,
                                    is_video=is_video,
                                    num_bytes=512,
                                ),
                                running_loop,
                            )
                            cand_head = fut.result(timeout=4.0)
                        except Exception:
                            cand_head = None
                        probed_stream_heads[full_cand_url] = cand_head

                    if not cand_head or len(cand_head) < 16:
                        return None
                    if is_video and verify_decrypted_mp4_header(cand_head):
                        return ResolvedCdnMediaOverride(raw_url=cand.raw_url, token=cand.token, key="")

                    seen_try: set[int] = set()
                    for seed_u64 in (*cand.seeds, *shared_tagged_seeds):
                        if seed_u64 in seen_try:
                            continue
                        seen_try.add(seed_u64)
                        if verify_isaac64_seed(cand_head, seed_u64, is_video=is_video):
                            return ResolvedCdnMediaOverride(
                                raw_url=cand.raw_url,
                                token=cand.token,
                                key=str(seed_u64),
                            )
                    return None

                return _verify_candidate

            def _scan_once(
                *,
                include_primary_wechat: bool = True,
                max_duration_sec: float | None = None,
                should_abort: Callable[[], bool] | None = None,
                post_click: bool = False,
            ) -> str | bytes | ResolvedCdnMediaOverride | None:
                primary_pid = self._wechat_pid_fn() if callable(self._wechat_pid_fn) else None
                verifier = _make_stream_verifier(post_click=post_click) if is_video else None
                return scan_proc_for_channels_key(
                    enc_head,
                    proc_root=self._proc_root,
                    primary_wechat_pid=primary_pid,
                    include_primary_wechat=include_primary_wechat,
                    raw_url=raw_url,
                    md5=item_md5,
                    object_id=object_id,
                    object_nonce_id=object_nonce_id,
                    title=title,
                    author=author,
                    is_video=is_video,
                    file_size=file_size,
                    width=width,
                    height=height,
                    duration_sec=duration_sec,
                    max_duration_sec=max_duration_sec,
                    should_abort=should_abort,
                    stream_verifier=verifier,
                    stats_out=last_scan_stats,
                )

            _scan_once.last_stats = last_scan_stats  # type: ignore[attr-defined]
            has_ui_recover = ui_recover_coro is not None
            found = await asyncio.to_thread(
                _scan_once,
                include_primary_wechat=not has_ui_recover,
                max_duration_sec=2.5 if has_ui_recover else 5.0,
                post_click=False,
            )
            if not found and ui_recover_coro is not None:
                try:
                    found = await ui_recover_coro(_scan_once)
                except Exception as exc:
                    logger.warning(
                        "Channels UI decode_key recovery failed for %s: %s",
                        log_label or object_id or raw_url[:64],
                        exc,
                    )
            if isinstance(found, ResolvedCdnMediaOverride):
                return found
            if isinstance(found, str) and found:
                _remember_key(found)
                return found
            if isinstance(found, bytes) and found:
                return found
            return None

        return _provide_key

    def _make_moment_channels_key_provider(
        self,
        meta: dict[str, Any],
    ) -> Callable[[bytes], Awaitable[str | bytes | ResolvedCdnMediaOverride | None]] | None:
        moment_id = str(meta.get("moment_id") or "").strip()
        index = int(meta.get("index") or 0)
        variant = str(meta.get("variant") or "full")
        raw_url = str(meta.get("raw_url") or "").strip()
        item_md5 = str(meta.get("md5") or "").strip().lower()
        object_id = str(meta.get("object_id") or "").strip()
        object_nonce_id = str(meta.get("object_nonce_id") or "").strip()
        title = str(meta.get("title") or "").strip()
        ch_author = str(meta.get("channels_author") or "").strip()
        is_video = bool(meta.get("is_video", True))
        file_size = int(meta.get("file_size") or 0)
        width = int(meta.get("width") or 0)
        height = int(meta.get("height") or 0)
        duration_sec = float(meta.get("duration_sec") or 0.0)
        cache_keys = [
            ck
            for ck in (
                f"md5:{item_md5}" if item_md5 else "",
                f"oid:{object_id}:{index}" if object_id else "",
                f"moment:{moment_id}:{index}:{variant}" if moment_id else "",
            )
            if ck
        ]
        ui_recover_coro: Callable[[Callable[..., Any]], Awaitable[Any]] | None = None
        if variant == "full" and callable(self._moments_channels_ui_key_recover_fn):
            recover_fn = self._moments_channels_ui_key_recover_fn

            async def _ui_recover(scan_once: Callable[..., Any]) -> Any:
                return await recover_fn(
                    moment_id,
                    meta=meta,
                    scan_fn=scan_once,
                    skip_initial_scan=True,
                )

            ui_recover_coro = _ui_recover

        return self._build_channels_key_provider(
            cache_keys=cache_keys,
            raw_url=raw_url,
            item_md5=item_md5,
            object_id=object_id,
            object_nonce_id=object_nonce_id,
            title=title,
            author=ch_author,
            is_video=is_video,
            file_size=file_size,
            width=width,
            height=height,
            duration_sec=duration_sec,
            ui_recover_coro=ui_recover_coro,
            log_label=f"moment:{moment_id}[{index}]",
        )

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

        item_md5 = str(target.get("md5") or "").strip().lower()
        object_id = str(ch.get("object_id") or "").strip()
        object_nonce_id = str(ch.get("object_nonce_id") or "").strip()
        ch_title = str(ch.get("title") or "").strip()
        ch_author = str(ch.get("author") or "").strip()
        file_size = int(target.get("size") or 0)
        width = int(target.get("width") or 0)
        height = int(target.get("height") or 0)
        duration_sec = float(target.get("duration_sec") or ch.get("duration_sec") or 0.0)
        svr_id = str(msg_item.get("svr_id") or "").strip()
        cache_keys = [
            ck
            for ck in (
                f"md5:{item_md5}" if item_md5 else "",
                f"oid:{object_id}:{int(index)}" if object_id else "",
                f"uid:{uid_s}:{int(index)}:{norm_tier}",
            )
            if ck
        ]

        if not key:
            for ck in cache_keys:
                cached_k = self._channels_decode_keys.get(ck)
                if cached_k:
                    self._channels_decode_keys.move_to_end(ck)
                    key = cached_k
                    break

        ui_recover_coro: Callable[[Callable[..., Any]], Awaitable[Any]] | None = None
        if norm_tier == "full" and callable(self._channels_ui_key_recover_fn):
            recover_fn = self._channels_ui_key_recover_fn

            async def _ui_recover(scan_once: Callable[..., Any]) -> Any:
                return await recover_fn(
                    thread_id,
                    msg_uid=uid_s,
                    svr_id=svr_id,
                    scan_fn=scan_once,
                    skip_initial_scan=True,
                )

            ui_recover_coro = _ui_recover

        _provide_key = self._build_channels_key_provider(
            cache_keys=cache_keys,
            raw_url=raw_url,
            item_md5=item_md5,
            object_id=object_id,
            object_nonce_id=object_nonce_id,
            title=ch_title,
            author=ch_author,
            is_video=is_video,
            file_size=file_size,
            width=width,
            height=height,
            duration_sec=duration_sec,
            ui_recover_coro=ui_recover_coro,
            log_label=f"{uid_s}[{index}]",
        )

        try:
            path, mime = await self.sns.resolve_cdn_media_file(
                cache_id=f"ch:{uid_s}:{int(index)}",
                raw_url=raw_url,
                token=token,
                key=key,
                is_video=is_video,
                variant=norm_tier,
                encrypted_hint=bool(key),
                key_provider=_provide_key,
            )
        except SnsError as exc:
            logger.warning(
                "Channels media resolve failed for %s[%s] (tier=%s, is_video=%s): %s",
                uid_s,
                index,
                norm_tier,
                is_video,
                exc,
            )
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

    # ------------------------------------------------------------------
    # Delegated ContactsRepository & MessageInspector APIs
    # ------------------------------------------------------------------

    def _refresh_contacts_if_needed(self, *, force: bool = False) -> None:
        self._contacts.refresh_contacts_if_needed(force=force)

    def _infer_self_identity(self) -> None:
        self._contacts.infer_self_identity()

    def _enrich_sticker_cdn_meta(self, data: dict[str, Any], media_hints: dict[str, Any]) -> None:
        self._contacts.enrich_sticker_cdn_meta(data, media_hints)

    def lookup_emoticon(self, md5: str) -> dict[str, str] | None:
        return self._contacts.lookup_emoticon(md5)

    def get_contacts(self) -> list[dict[str, Any]]:
        return self._contacts.get_contacts()

    def get_contact_labels(self) -> list[dict[str, Any]]:
        return self._contacts.get_contact_labels()

    def resolve_contact_target(self, thread_id: str, *, force_refresh: bool = False) -> dict[str, Any] | None:
        return self._contacts.resolve_contact_target(thread_id, force_refresh=force_refresh)

    def get_group_members(self, room_id: str) -> dict[str, Any] | None:
        return self._contacts.get_group_members(room_id)

    def get_avatar(self, wx_id: str) -> tuple[bytes, str] | None:
        return self._contacts.get_avatar(wx_id)

    def find_friend_contact(self, wxid: str = "", *, nickname: str = "") -> dict[str, Any] | None:
        return self._contacts.find_friend_contact(wxid, nickname=nickname)

    def _find_thread_table(self, thread_id: str) -> tuple[str, str] | None:
        return self._inspector.find_thread_table(thread_id)

    def get_max_local_id(self, thread_id: str) -> int:
        return self._inspector.get_max_local_id(thread_id)

    def query_outbound_server_id(self, thread_id: str, local_id: int) -> str | None:
        return self._inspector.query_outbound_server_id(thread_id, local_id)

    def _query_outbound_list_after(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        return self._inspector.query_outbound_list_after(thread_id, after_local_id, limit=limit)

    def _query_outbound_after(self, thread_id: str, after_local_id: int) -> dict[str, Any] | None:
        hits = self._inspector.query_outbound_list_after(thread_id, after_local_id, limit=1)
        return hits[0] if hits else None

    async def wait_for_outbound_message(
        self,
        thread_id: str,
        after_local_id: int,
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        hits = await self.wait_for_outbound_messages(
            thread_id, after_local_id, expected_count=1, timeout=timeout
        )
        return hits[0] if hits else None

    async def wait_for_outbound_messages(
        self,
        thread_id: str,
        after_local_id: int,
        expected_count: int = 1,
        timeout: float = 12.0,
    ) -> list[dict[str, Any]]:
        return await self._inspector.wait_for_outbound_messages(
            thread_id, after_local_id, expected_count=expected_count, timeout=timeout
        )

    async def wait_for_payment_claim(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        kind: str,
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        return await self._inspector.wait_for_payment_claim(
            thread_id, after_local_id, kind=kind, timeout=timeout
        )

    def inspect_revocable_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        now_ts: float | int | None = None,
        max_offset: int = 25,
    ) -> dict[str, Any] | None:
        return self._inspector.inspect_revocable_message(
            thread_id,
            msg_uid=msg_uid,
            svr_id=svr_id,
            now_ts=now_ts,
            max_offset=max_offset,
        )

    async def wait_for_revoke_confirm(
        self,
        thread_id: str,
        target_local_id: int,
        after_local_id: int,
        *,
        svr_id: str = "",
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        return await self._inspector.wait_for_revoke_confirm(
            thread_id, target_local_id, after_local_id, svr_id=svr_id, timeout=timeout
        )

    async def wait_for_outbound_moment(
        self,
        after_tid_u64: int,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any] | None:
        return await self._inspector.wait_for_outbound_moment(after_tid_u64, timeout=timeout)

    async def wait_for_moment_like_state(
        self,
        moment_id: str,
        *,
        expected_liked: bool,
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        return await self._inspector.wait_for_moment_like_state(
            moment_id,
            expected_liked=expected_liked,
            timeout=timeout,
        )

    async def wait_for_moment_comment(
        self,
        moment_id: str,
        *,
        expected_text: str,
        before_self_count: int = 0,
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        return await self._inspector.wait_for_moment_comment(
            moment_id,
            expected_text=expected_text,
            before_self_count=before_self_count,
            timeout=timeout,
        )

    def suppress_session_read(self, thread_id: str, *, duration_sec: float = 8.0) -> None:
        self._contacts.suppress_session_read(thread_id, duration_sec=duration_sec)

    def get_message_item(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any] | None:
        return self._inspector.get_message_item(
            thread_id,
            msg_uid=msg_uid,
            svr_id=svr_id,
            media_msg_types=_MEDIA_MSG_TYPES,
            force_refresh=force_refresh,
        )

    def inspect_target_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        max_offset: int = 25,
    ) -> dict[str, Any] | None:
        return self._inspector.inspect_target_message(
            thread_id,
            msg_uid=msg_uid,
            svr_id=svr_id,
            max_offset=max_offset,
        )

    def inspect_latest_incoming_message(self, thread_id: str) -> dict[str, Any] | None:
        return self._inspector.inspect_latest_incoming_message(thread_id)

    def list_recent_messages_window(
        self,
        thread_id: str,
        *,
        min_local_id: int,
        context_before: int = 4,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        return self._inspector.list_recent_messages_window(
            thread_id,
            min_local_id=min_local_id,
            context_before=context_before,
            limit=limit,
        )

    async def wait_for_media_landing(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        timeout: float = 120.0,
        require_original: bool = False,
        min_better_than_size: int = 0,
    ) -> dict[str, Any] | None:
        return await self._inspector.wait_for_media_landing(
            thread_id,
            msg_uid=msg_uid,
            svr_id=svr_id,
            timeout=timeout,
            require_original=require_original,
            min_better_than_size=min_better_than_size,
        )

    async def wait_for_pat_confirm(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        timeout: float = 4.0,
    ) -> dict[str, Any] | None:
        return await self._inspector.wait_for_pat_confirm(thread_id, after_local_id, timeout=timeout)

    async def wait_for_new_contact(
        self,
        wxid: str = "",
        *,
        nickname: str = "",
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        return await self._inspector.wait_for_new_contact(wxid, nickname=nickname, timeout=timeout)
