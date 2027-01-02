"""Async daemon entrypoint (`python -m wechat_box`) wiring supervisor, DB watcher, UIQueue, and wechatd."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import signal
import threading
from pathlib import Path
from typing import Any

from wechat_box.atspi_tree import (
    LinuxAtspiBackend,
    async_get_chat_workspace_root,
    detect_login_state,
    detect_logout_reason,
)
from wechat_box.config import (
    DaemonConfig,
    discover_db_storage_dir,
    load_daemon_config,
    resolve_bearer_token,
)
from wechat_box.mem import maybe_trim_memory_async, schedule_trim_memory
from wechat_box.process import (
    ProcessSupervisor,
    SupervisorConfig,
    query_visible_x11_windows_with_pids,
)
from wechat_box.server import WeChatdServer
from wechat_box.ui_queue import UIQueue
from wechat_box.voip import VoipManager
from wechat_box.x11_input import (
    JitterConfig,
    LinuxX11Backend,
    PulseAudioPlayer,
    parse_geometry_viewport,
)

logger = logging.getLogger("wechat_box")


class WeChatBoxDaemon:
    """Coordinates process supervision, read-only key extraction, DBWatcher, UIQueue, and wechatd."""

    def __init__(self, config: DaemonConfig) -> None:
        self.config = config
        self._stop_event = asyncio.Event()
        self._bg_tasks: list[asyncio.Task[None]] = []

        self.supervisor = ProcessSupervisor(
            SupervisorConfig(
                display=config.display,
                vnc_geometry=config.vnc_geometry,
                vnc_depth=config.vnc_depth,
                novnc_host=config.novnc_host,
                novnc_port=config.novnc_port,
                novnc_token=config.novnc_token,
                wechat_bin=config.wechat_bin,
                wechat_home=config.wechat_home,
                wechat_proxy=config.wechat_proxy,
                tun_ipv4=config.tun_ipv4,
                bypass_cidrs=config.bypass_cidrs,
            )
        )
        self.atspi = LinuxAtspiBackend()
        self.jitter = JitterConfig(min_ms=config.jitter_min_ms, max_ms=config.jitter_max_ms)
        self.x11 = LinuxX11Backend(
            display=config.display,
            jitter=self.jitter,
            viewport=parse_geometry_viewport(config.vnc_geometry),
        )
        self.audio_player = PulseAudioPlayer(
            sink_name=self.supervisor.config.pulse_sink_name,
            ready_fn=lambda: self.supervisor.virtual_mic_ready,
            env_fn=lambda: self.supervisor.pulse_client_env,
        )

        self._pool: Any = None
        self._watcher: Any = None
        self._watcher_started = False
        self._keys_cache_path = config.db_keys_path or (config.wechat_home / ".wxbridge" / "db_keys.json")
        self._event_db_path = config.wechat_home / ".wxbridge" / "events.db"
        self._dat_key_lock = threading.Lock()
        self._db_key_lock = threading.Lock()

        self._init_watcher_placeholder()

        self.ui_queue = UIQueue(
            atspi=self.atspi,
            x11=self.x11,
            watcher=self._watcher,
            audio_player=self.audio_player,
            jitter=self.jitter,
            db_confirm_timeout=config.db_confirm_timeout,
            switch_settle_sec=config.switch_settle_sec,
            mention_settle_sec=config.mention_settle_sec,
            strict_title_verify=config.strict_title_verify,
            title_verify_retries=config.title_verify_retries,
            title_verify_interval_ms=config.title_verify_interval_ms,
            send_timeout_s=config.send_timeout_s,
            queue_wait_timeout_s=config.queue_wait_timeout_s,
            history_max_offset=config.history_max_offset,
            history_max_scroll_steps=config.history_max_scroll_steps,
            wechat_running_fn=lambda: self.supervisor.is_wechat_running,
        )
        self._vis_win_cache: tuple[float, tuple[set[int], list[str]] | None] = (0.0, None)
        self.voip = VoipManager(
            atspi=self.atspi,
            watcher=self._watcher,
            supervisor=self.supervisor,
            poll_interval=config.voip_poll_interval,
            online=False,
            visible_windows_fn=self._probe_visible_x11_windows_cached,
        )

        token = resolve_bearer_token(config)
        self.server = WeChatdServer(
            token=token,
            watcher=self._watcher,
            ui_queue=self.ui_queue,
            atspi=self.atspi,
            supervisor=self.supervisor,
            sock_path=config.sock_path,
            host=config.tcp_host,
            port=config.tcp_port,
            staging_dir=config.staging_dir,
            token_file=config.token_file,
        )

    def _init_watcher_placeholder(self) -> None:
        from wechat_box.dat_decrypt import parse_v4_aes_key
        from wechat_box.db_watcher import DBWatcher
        from wechat_box.key_extractor import KeyExtractor
        from wechat_box.sqlcipher_pool import SQLCipherPool

        self._event_db_path.parent.mkdir(parents=True, exist_ok=True)
        discovered_db_dir = discover_db_storage_dir(self.config.wechat_home)
        self._initial_discovered_db_dir: Path | None = discovered_db_dir
        initial_db_dir = discovered_db_dir or (
            self.config.wechat_home / "xwechat_files"
        )
        initial_dat_aes_key = parse_v4_aes_key(os.environ.get("WECHAT_DAT_AES_KEY", ""))
        initial_dat_xor_key: int | None = None
        if initial_dat_aes_key is None:
            initial_dat_aes_key, initial_dat_xor_key = KeyExtractor(
                db_storage_dir=initial_db_dir,
                keys_cache_path=self._keys_cache_path,
            ).load_cached_dat_keys()

        self._pool = SQLCipherPool(db_storage_dir=initial_db_dir, keys={})
        watcher_kwargs: dict[str, Any] = {
            "pool": self._pool,
            "event_db_path": self._event_db_path,
            "media_root": initial_db_dir.parent,
            "poll_interval": self.config.wal_poll_interval,
            "media_wait_timeout": self.config.media_wait_timeout,
            "max_events": self.config.event_ring_capacity,
            "dat_xor_key": initial_dat_xor_key,
            "dat_aes_key": initial_dat_aes_key,
            "ensure_dat_aes_key_fn": self._ensure_dat_aes_key,
            "ensure_db_keys_fn": self._ensure_db_keys,
        }
        sig_params = inspect.signature(DBWatcher).parameters
        if "start_from_high_watermark" in sig_params:
            watcher_kwargs["start_from_high_watermark"] = self.config.start_from_high_watermark
        if "media_original_grace_s" in sig_params:
            watcher_kwargs["media_original_grace_s"] = self.config.media_original_grace_s
        if "wait_backoff_s" in sig_params:
            watcher_kwargs["wait_backoff_s"] = self.config.wait_backoff_s
        elif "media_wait_backoff_s" in sig_params:
            watcher_kwargs["media_wait_backoff_s"] = self.config.wait_backoff_s

        self._watcher = DBWatcher(**watcher_kwargs)

    def _ensure_dat_aes_key(self) -> bytes | None:
        """Read-only extraction/loading of the V4 V2 `.dat` 16-byte AES key (thread-safe)."""
        if self._watcher is not None and self._watcher.dat_aes_key is not None:
            return self._watcher.dat_aes_key
        with self._dat_key_lock:
            if self._watcher is not None and self._watcher.dat_aes_key is not None:
                return self._watcher.dat_aes_key
            from wechat_box.key_extractor import KeyExtractor

            pid = self.supervisor.wechat_pid
            db_dir = discover_db_storage_dir(self.config.wechat_home)
            if db_dir is None:
                return None
            extractor = KeyExtractor(db_storage_dir=db_dir, keys_cache_path=self._keys_cache_path)
            if pid is None:
                key, xor_key = extractor.load_cached_dat_keys()
            else:
                key = extractor.extract_dat_aes_key_for_pid(pid, media_root=db_dir.parent)
                _, xor_key = extractor.load_cached_dat_keys()
            if key is not None and self._watcher is not None:
                self._watcher.dat_aes_key = key
                if xor_key is not None and self._watcher.dat_xor_key is None:
                    self._watcher.dat_xor_key = xor_key
            return key

    def _ensure_db_keys(self) -> dict[str, str]:
        """On-demand read-only SQLCipher 4 key extraction for cold shards (e.g. `media_0.db`)."""
        with self._db_key_lock:
            from wechat_box.key_extractor import KeyExtractor

            db_dir = discover_db_storage_dir(self.config.wechat_home)
            if db_dir is None:
                return {}
            extractor = KeyExtractor(db_storage_dir=db_dir, keys_cache_path=self._keys_cache_path)
            pid = self.supervisor.wechat_pid
            if pid is None:
                keys = extractor.load_cached_keys()
            else:
                keys = extractor.extract_for_pid(pid, ignore_backoff=True)
            if keys:
                self._apply_keys(keys)
            return keys

    @staticmethod
    def _discover_db_files(db_dir: Path | None) -> frozenset[str]:
        if db_dir is None or not db_dir.is_dir():
            return frozenset()
        out: set[str] = set()
        with contextlib.suppress(OSError):
            for path in db_dir.rglob("*.db"):
                if path.is_file():
                    out.add(path.relative_to(db_dir).as_posix())
        return frozenset(out)

    def _switch_active_db_dir(self, db_dir: Path) -> None:
        set_storage = getattr(self._pool, "set_storage_dir", None)
        if callable(set_storage):
            set_storage(db_dir)
        elif hasattr(self._pool, "db_storage_dir"):
            self._pool.db_storage_dir = db_dir

        set_media_root = getattr(self._watcher, "set_media_root", None)
        if callable(set_media_root):
            try:
                set_media_root(db_dir.parent, reset_account=True)
            except TypeError:
                set_media_root(db_dir.parent)
        elif hasattr(self._watcher, "media_root"):
            self._watcher.media_root = db_dir.parent

    async def _key_extraction_loop(self) -> None:
        from wechat_box.key_extractor import KeyExtractor

        loop = asyncio.get_running_loop()
        known_keys: dict[str, str] = {}
        active_db_dir: Path | None = self._initial_discovered_db_dir
        base_interval = max(0.2, float(self.config.key_poll_interval))
        max_interval = max(base_interval, 120.0)
        poll_interval = base_interval
        last_pid: int | None = None
        last_db_files: frozenset[str] = frozenset()
        last_unkeyed_sigs: dict[str, tuple[int, int]] = {}

        while not self._stop_event.is_set():
            try:
                pid = self.supervisor.wechat_pid
                db_dir = await asyncio.to_thread(discover_db_storage_dir, self.config.wechat_home)
                db_files = await asyncio.to_thread(self._discover_db_files, db_dir)

                unkeyed_sigs: dict[str, tuple[int, int]] = {}
                if db_dir is not None:
                    for rel_db in db_files:
                        if rel_db in known_keys:
                            continue
                        db_p = db_dir / rel_db
                        wal_p = Path(f"{db_p}-wal")
                        with contextlib.suppress(OSError):
                            db_mt = db_p.stat().st_mtime_ns
                            wal_mt = wal_p.stat().st_mtime_ns if wal_p.exists() else 0
                            unkeyed_sigs[rel_db] = (db_mt, wal_mt)

                pid_changed = pid != last_pid
                db_files_changed = db_files != last_db_files or unkeyed_sigs != last_unkeyed_sigs
                if pid_changed or db_files_changed:
                    poll_interval = base_interval
                last_pid = pid
                last_db_files = db_files
                last_unkeyed_sigs = unkeyed_sigs

                if db_dir is not None and db_dir != active_db_dir:
                    active_db_dir = db_dir
                    poll_interval = base_interval
                    self._switch_active_db_dir(db_dir)

                if pid is not None and db_dir is not None:
                    extractor = KeyExtractor(db_storage_dir=db_dir, keys_cache_path=self._keys_cache_path)
                    cached = await asyncio.to_thread(extractor.load_cached_keys)
                    if cached and not known_keys:
                        known_keys.update(cached)
                        self._apply_keys(known_keys)

                    extracted = await loop.run_in_executor(None, extractor.extract_for_pid, pid)
                    schedule_trim_memory(min_interval=30.0)
                    has_updates = bool(extracted) and any(known_keys.get(k) != v for k, v in extracted.items())
                    if has_updates:
                        known_keys.update(extracted)
                        self._apply_keys(known_keys)
                        poll_interval = base_interval
                        logger.info("Updated SQLCipher keys for %d database(s)", len(known_keys))
                    elif known_keys and extracted and not pid_changed and not db_files_changed:
                        poll_interval = min(max_interval, poll_interval * 2.0)
                    else:
                        poll_interval = base_interval

                    if known_keys and not self._watcher_started:
                        await self._watcher.start()
                        self._watcher_started = True
                        logger.info("DBWatcher started for %s", db_dir)

                    if self._watcher.dat_aes_key is None:
                        dat_key = await loop.run_in_executor(None, self._ensure_dat_aes_key)
                        if dat_key is not None:
                            logger.info("Recovered V4 V2 .dat AES-128-ECB key")
                else:
                    poll_interval = base_interval
            except asyncio.CancelledError:
                raise
            except Exception:
                poll_interval = base_interval
                logger.exception("Key extraction loop iteration failed")

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=poll_interval)

    def _apply_keys(self, keys: dict[str, str]) -> None:
        if hasattr(self._pool, "update_keys"):
            self._pool.update_keys(keys)
        elif hasattr(self._pool, "keys"):
            self._pool.keys.update(keys)

    def _probe_visible_x11_windows_cached(self) -> tuple[set[int], list[str]] | None:
        import time as _time_mod

        now = _time_mod.monotonic()
        cached_at, cached_val = self._vis_win_cache
        if (now - cached_at) < 0.35:
            return cached_val
        fresh = query_visible_x11_windows_with_pids(self.config.display)
        self._vis_win_cache = (now, fresh)
        return fresh

    async def _auth_poll_loop(self) -> None:
        last_signature: tuple[str, str, str, str] | None = None
        while not self._stop_event.is_set():
            next_wait = self.config.auth_poll_interval
            if self.ui_queue.queue_depth == 0:
                try:
                    running = self.supervisor.is_wechat_running
                    root = (
                        await async_get_chat_workspace_root(
                            self.atspi,
                            include_messages=False,
                            include_chats_list=False,
                        )
                        if running
                        else None
                    )
                    self.server.update_cached_atspi_root(root)
                    state = detect_login_state(root, running)
                    logout_reason = detect_logout_reason(root)
                    wxid = str(getattr(self._watcher, "self_wxid", "") or "")
                    nickname = str(getattr(self._watcher, "self_nickname", "") or "")
                    self.voip.set_online(state == "online")
                    if state == "online" and wxid:
                        next_wait = max(self.config.auth_poll_interval, 5.0)
                    sig = (state, wxid, nickname, logout_reason)
                    if sig != last_signature:
                        last_signature = sig
                        payload: dict[str, Any] = {"login_state": state, "wxid": wxid, "nickname": nickname}
                        if logout_reason:
                            payload["logout_reason"] = logout_reason
                        self._watcher.emit_event("auth.changed", payload)
                        logger.info(
                            "Auth state changed: state=%s reason=%s wxid=%s",
                            state,
                            logout_reason or "-",
                            wxid or "<unknown>",
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Auth state poll iteration failed")

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=next_wait)

    async def _memory_hygiene_loop(self, interval_sec: float = 300.0) -> None:
        """Periodically close idle DB handles, shrink SQLite page caches, and trim glibc arenas."""
        wait_s = max(30.0, float(interval_sec))
        while not self._stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_s)
            if self._stop_event.is_set():
                break
            try:
                if self._pool is not None and hasattr(self._pool, "shrink_memory"):
                    await asyncio.to_thread(self._pool.shrink_memory, idle_close_sec=300.0)
                if self._watcher is not None and hasattr(self._watcher, "shrink_memory"):
                    await asyncio.to_thread(self._watcher.shrink_memory)
                await maybe_trim_memory_async(min_interval=0.0, collect=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("wechat_box memory hygiene iteration failed", exc_info=True)

    async def start(self) -> None:
        await self.supervisor.start()
        await self.server.start()
        await self.voip.start()
        self._bg_tasks = [
            asyncio.create_task(self._key_extraction_loop(), name="key-extractor"),
            asyncio.create_task(self._auth_poll_loop(), name="auth-poller"),
            asyncio.create_task(self._memory_hygiene_loop(), name="memory-hygiene"),
        ]
        schedule_trim_memory(min_interval=0.0, collect=True)

    async def stop(self) -> None:
        self._stop_event.set()
        for task in self._bg_tasks:
            task.cancel()
        for task in self._bg_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._bg_tasks.clear()

        await self.voip.stop()
        await self.server.stop()
        if self._watcher_started:
            with contextlib.suppress(Exception):
                await self._watcher.stop()
            self._watcher_started = False
        if self._pool is not None and hasattr(self._pool, "close"):
            with contextlib.suppress(Exception):
                self._pool.close()
        await self.supervisor.stop()
        if hasattr(self.x11, "close"):
            with contextlib.suppress(Exception):
                self.x11.close()
        if hasattr(self.atspi, "close"):
            with contextlib.suppress(Exception):
                self.atspi.close()

    async def run_forever(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self._stop_event.set)

        await self.start()
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()


def main() -> None:
    config = load_daemon_config()
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    daemon = WeChatBoxDaemon(config)
    try:
        asyncio.run(daemon.run_forever())
    except KeyboardInterrupt:
        pass


__all__ = [
    "DaemonConfig",
    "WeChatBoxDaemon",
    "discover_db_storage_dir",
    "load_daemon_config",
    "main",
    "resolve_bearer_token",
]


if __name__ == "__main__":
    main()
