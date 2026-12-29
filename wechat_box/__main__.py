"""Async daemon entrypoint (`python -m wechat_box`) wiring supervisor, DB watcher, UIQueue, and wechatd."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wechat_box.atspi_tree import LinuxAtspiBackend, detect_login_state
from wechat_box.process import DEFAULT_BYPASS_CIDRS, ProcessSupervisor, SupervisorConfig
from wechat_box.server import WeChatdServer
from wechat_box.ui_queue import UIQueue
from wechat_box.voip import VoipManager
from wechat_box.x11_input import JitterConfig, LinuxX11Backend, PulseAudioPlayer

logger = logging.getLogger("wechat_box")


@dataclass
class DaemonConfig:
    """Runtime configuration resolved from environment variables and optional config.toml."""

    display: str = ":1"
    vnc_geometry: str = "1280x800"
    vnc_depth: int = 24
    novnc_host: str = "127.0.0.1"
    novnc_port: int = 6080
    wechat_bin: str = "/opt/wechat/wechat"
    wechat_home: Path = Path("/var/lib/wechat")
    wechat_proxy: str = ""
    bypass_cidrs: tuple[str, ...] = DEFAULT_BYPASS_CIDRS
    sock_path: Path | None = Path("/run/wxbridge/wechatd.sock")
    tcp_host: str | None = None
    tcp_port: int | None = None
    token: str = ""
    token_file: Path = Path("/run/wxbridge/token")
    staging_dir: Path = Path("/run/wxbridge/staging")
    db_keys_path: Path | None = None
    jitter_min_ms: float = 35.0
    jitter_max_ms: float = 110.0
    switch_settle_sec: float = 0.25
    mention_settle_sec: float = 0.20
    db_confirm_timeout: float = 8.0
    media_wait_timeout: float = 3.0
    wal_poll_interval: float = 0.25
    event_ring_capacity: int = 20000
    auth_poll_interval: float = 2.0
    key_poll_interval: float = 3.0
    voip_poll_interval: float = 0.4
    voip_video_quality: str = "360p"
    voip_auto_orientation: bool = True
    v4l2_device: str = ""
    log_level: str = "INFO"


def _load_optional_toml(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        logger.warning("Failed to read TOML config %s", path, exc_info=True)
        return {}


def _resolve_toml_path(source: dict[str, str], config_path: Path | str | None = None) -> Path | None:
    if config_path is not None:
        return Path(config_path)
    cfg_path_raw = source.get("WXBRIDGE_CONFIG", "").strip()
    if cfg_path_raw:
        return Path(cfg_path_raw)
    for candidate in (
        Path("/etc/wxbridge/config.toml"),
        Path("config.toml"),
        Path("/etc/wxbridge/config.example.toml"),
    ):
        if candidate.is_file():
            return candidate
    return None


def _pick_first(mapping: dict[str, Any], keys: tuple[str, ...], default: Any) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _parse_bool(val: Any, *, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    raw = str(val if val is not None else "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def load_daemon_config(
    env: dict[str, str] | None = None,
    *,
    config_path: Path | str | None = None,
) -> DaemonConfig:
    source = dict(os.environ) if env is None else env
    toml_path = _resolve_toml_path(source, config_path=config_path)
    toml_data = _load_optional_toml(toml_path)

    box_cfg = toml_data.get("wechat_box", {}) if isinstance(toml_data.get("wechat_box"), dict) else {}
    ui_cfg = toml_data.get("ui", {}) if isinstance(toml_data.get("ui"), dict) else {}
    watcher_cfg = toml_data.get("watcher", {}) if isinstance(toml_data.get("watcher"), dict) else {}
    media_cfg = toml_data.get("media", {}) if isinstance(toml_data.get("media"), dict) else {}
    bridge_cfg = toml_data.get("bridge", {}) if isinstance(toml_data.get("bridge"), dict) else {}
    log_cfg = toml_data.get("logging", {}) if isinstance(toml_data.get("logging"), dict) else {}

    bypass_raw = source.get("WECHAT_PROXY_BYPASS_CIDRS", "").strip()
    if bypass_raw:
        bypass_cidrs = tuple(c.strip() for c in bypass_raw.split(",") if c.strip())
    elif isinstance(box_cfg.get("proxy_bypass_cidrs"), list) and box_cfg["proxy_bypass_cidrs"]:
        bypass_cidrs = tuple(str(c).strip() for c in box_cfg["proxy_bypass_cidrs"] if str(c).strip())
    else:
        bypass_cidrs = DEFAULT_BYPASS_CIDRS

    sock_default = str(box_cfg.get("sock_path") or "/run/wxbridge/wechatd.sock")
    sock_raw = source.get("WECHATD_SOCK", sock_default).strip()
    tcp_host = source.get("WECHATD_HOST", "").strip() or None
    tcp_port_raw = source.get("WECHATD_PORT", "").strip()
    tcp_port = int(tcp_port_raw) if tcp_port_raw else None

    db_keys_raw = source.get("WECHATD_DB_KEYS_PATH", str(box_cfg.get("db_keys_path") or "")).strip()
    db_keys_path = Path(db_keys_raw) if db_keys_raw else None

    jitter_min = float(
        source.get("UI_JITTER_MIN_MS", _pick_first(ui_cfg, ("min_jitter_ms", "jitter_min_ms"), 35.0))
    )
    jitter_max = float(
        source.get("UI_JITTER_MAX_MS", _pick_first(ui_cfg, ("max_jitter_ms", "jitter_max_ms"), 110.0))
    )
    switch_settle_sec = float(_pick_first(ui_cfg, ("search_wait_ms",), 250.0)) / 1000.0
    mention_settle_sec = float(_pick_first(ui_cfg, ("mention_popup_wait_ms",), 200.0)) / 1000.0
    db_confirm_timeout = float(
        source.get(
            "UI_DB_CONFIRM_TIMEOUT",
            _pick_first(ui_cfg, ("db_confirm_timeout_s", "db_confirm_timeout"), 8.0),
        )
    )
    media_wait_timeout = float(
        source.get(
            "MEDIA_WAIT_TIMEOUT",
            _pick_first(media_cfg, ("max_wait_s", "wait_timeout"), 3.0),
        )
    )
    wal_poll_interval = float(_pick_first(watcher_cfg, ("wal_poll_interval_s",), 0.25))
    event_ring_capacity = int(_pick_first(watcher_cfg, ("event_ring_capacity",), 20000))
    voip_poll_interval = float(
        source.get("VOIP_POLL_INTERVAL_S", _pick_first(box_cfg, ("voip_poll_interval_s",), 0.4))
    )
    voip_video_quality = str(
        source.get(
            "VOIP_VIDEO_QUALITY",
            _pick_first(
                media_cfg,
                ("voip_video_quality",),
                _pick_first(box_cfg, ("voip_video_quality",), bridge_cfg.get("voip_video_quality", "360p")),
            ),
        )
        or "360p"
    ).strip()
    voip_auto_orientation = _parse_bool(
        source.get(
            "VOIP_VIDEO_AUTO_ORIENTATION",
            _pick_first(
                media_cfg,
                ("voip_video_auto_orientation",),
                _pick_first(box_cfg, ("voip_video_auto_orientation",), bridge_cfg.get("voip_video_auto_orientation")),
            ),
        ),
        default=True,
    )
    v4l2_device = str(source.get("WECHAT_V4L2_DEVICE", box_cfg.get("v4l2_device", "")) or "").strip()
    log_level = str(source.get("LOG_LEVEL") or log_cfg.get("level") or "INFO").upper()

    return DaemonConfig(
        display=source.get("DISPLAY", str(box_cfg.get("display") or ":1")),
        vnc_geometry=source.get("VNC_GEOMETRY", str(box_cfg.get("geometry") or "1280x800")),
        vnc_depth=int(source.get("VNC_DEPTH", "24")),
        novnc_host=source.get("NOVNC_HOST", "127.0.0.1"),
        novnc_port=int(source.get("NOVNC_PORT", "6080")),
        wechat_bin=source.get("WECHAT_BIN", str(box_cfg.get("wechat_bin") or "/opt/wechat/wechat")),
        wechat_home=Path(source.get("WECHAT_HOME", str(box_cfg.get("wechat_home") or "/var/lib/wechat"))),
        wechat_proxy=source.get("WECHAT_PROXY", "").strip(),
        bypass_cidrs=bypass_cidrs,
        sock_path=Path(sock_raw) if (sock_raw and tcp_host is None) else None,
        tcp_host=tcp_host,
        tcp_port=tcp_port,
        token=source.get("WECHATD_TOKEN", "").strip(),
        token_file=Path(source.get("WECHATD_TOKEN_FILE", str(box_cfg.get("token_file") or "/run/wxbridge/token"))),
        staging_dir=Path(
            source.get("WECHATD_STAGING_DIR", str(box_cfg.get("staging_dir") or "/run/wxbridge/staging"))
        ),
        db_keys_path=db_keys_path,
        jitter_min_ms=jitter_min,
        jitter_max_ms=jitter_max,
        switch_settle_sec=switch_settle_sec,
        mention_settle_sec=mention_settle_sec,
        db_confirm_timeout=db_confirm_timeout,
        media_wait_timeout=media_wait_timeout,
        wal_poll_interval=wal_poll_interval,
        event_ring_capacity=event_ring_capacity,
        voip_poll_interval=voip_poll_interval,
        voip_video_quality=voip_video_quality,
        voip_auto_orientation=voip_auto_orientation,
        v4l2_device=v4l2_device,
        log_level=log_level,
    )


def resolve_bearer_token(config: DaemonConfig) -> str:
    if config.token:
        return config.token
    if config.token_file.is_file():
        token = config.token_file.read_text(encoding="utf-8").strip()
        if token:
            return token
    raise RuntimeError(f"Bearer token not configured via WECHATD_TOKEN or {config.token_file}")


def discover_db_storage_dir(wechat_home: Path) -> Path | None:
    """Locate the active WeChat 4.x `db_storage` directory under WECHAT_HOME."""
    candidates = [
        wechat_home / "xwechat_files",
        wechat_home / "Documents" / "xwechat_files",
    ]
    for base in candidates:
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if not entry.is_dir():
                continue
            db_dir = entry / "db_storage"
            if db_dir.is_dir():
                return db_dir
            if entry.name == "db_storage":
                return entry
    return None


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
                wechat_bin=config.wechat_bin,
                wechat_home=config.wechat_home,
                wechat_proxy=config.wechat_proxy,
                bypass_cidrs=config.bypass_cidrs,
                v4l2_device=config.v4l2_device,
            )
        )
        self.atspi = LinuxAtspiBackend()
        self.jitter = JitterConfig(min_ms=config.jitter_min_ms, max_ms=config.jitter_max_ms)
        self.x11 = LinuxX11Backend(display=config.display, jitter=self.jitter)
        self.audio_player = PulseAudioPlayer(sink_name=self.supervisor.config.pulse_sink_name)

        self._pool: Any = None
        self._watcher: Any = None
        self._watcher_started = False
        self._keys_cache_path = config.db_keys_path or (config.wechat_home / ".wxbridge" / "db_keys.json")
        self._event_db_path = config.wechat_home / ".wxbridge" / "events.db"
        self._dat_key_lock = threading.Lock()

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
            wechat_running_fn=lambda: self.supervisor.is_wechat_running,
        )
        self.voip = VoipManager(
            atspi=self.atspi,
            ui_queue=self.ui_queue,
            watcher=self._watcher,
            supervisor=self.supervisor,
            poll_interval=config.voip_poll_interval,
            video_quality=config.voip_video_quality,
            auto_orientation=config.voip_auto_orientation,
            shm_dir=config.sock_path.parent if config.sock_path is not None else None,
        )
        self.ui_queue.set_voip_active_fn(lambda: self.voip.has_active_call)

        token = resolve_bearer_token(config)
        self.server = WeChatdServer(
            token=token,
            watcher=self._watcher,
            ui_queue=self.ui_queue,
            atspi=self.atspi,
            supervisor=self.supervisor,
            voip=self.voip,
            sock_path=config.sock_path,
            host=config.tcp_host,
            port=config.tcp_port,
            staging_dir=config.staging_dir,
        )

    def _init_watcher_placeholder(self) -> None:
        from wechat_box.dat_decrypt import parse_v4_aes_key
        from wechat_box.db_watcher import DBWatcher
        from wechat_box.key_extractor import KeyExtractor
        from wechat_box.sqlcipher_pool import SQLCipherPool

        self._event_db_path.parent.mkdir(parents=True, exist_ok=True)
        initial_db_dir = discover_db_storage_dir(self.config.wechat_home) or (
            self.config.wechat_home / "xwechat_files"
        )
        initial_dat_aes_key = parse_v4_aes_key(os.environ.get("WECHAT_DAT_AES_KEY", ""))
        if initial_dat_aes_key is None:
            initial_dat_aes_key = KeyExtractor(
                db_storage_dir=initial_db_dir,
                keys_cache_path=self._keys_cache_path,
            ).load_cached_dat_aes_key()

        self._pool = SQLCipherPool(db_storage_dir=initial_db_dir, keys={})
        self._watcher = DBWatcher(
            pool=self._pool,
            event_db_path=self._event_db_path,
            media_root=initial_db_dir.parent,
            poll_interval=self.config.wal_poll_interval,
            media_wait_timeout=self.config.media_wait_timeout,
            max_events=self.config.event_ring_capacity,
            dat_aes_key=initial_dat_aes_key,
            ensure_dat_aes_key_fn=self._ensure_dat_aes_key,
        )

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
                key = extractor.load_cached_dat_aes_key()
            else:
                key = extractor.extract_dat_aes_key_for_pid(pid, media_root=db_dir.parent)
            if key is not None and self._watcher is not None:
                self._watcher.dat_aes_key = key
            return key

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

    async def _key_extraction_loop(self) -> None:
        from wechat_box.key_extractor import KeyExtractor

        loop = asyncio.get_running_loop()
        known_keys: dict[str, str] = {}
        active_db_dir: Path | None = None
        base_interval = max(0.2, float(self.config.key_poll_interval))
        max_interval = max(base_interval, 120.0)
        poll_interval = base_interval
        last_pid: int | None = None
        last_db_files: frozenset[str] = frozenset()

        while not self._stop_event.is_set():
            if self.voip.has_active_call:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=base_interval)
                continue

            try:
                pid = self.supervisor.wechat_pid
                db_dir = discover_db_storage_dir(self.config.wechat_home)
                db_files = await asyncio.to_thread(self._discover_db_files, db_dir)

                pid_changed = pid != last_pid
                db_files_changed = db_files != last_db_files
                if pid_changed or db_files_changed:
                    poll_interval = base_interval
                last_pid = pid
                last_db_files = db_files

                if db_dir is not None and db_dir != active_db_dir:
                    active_db_dir = db_dir
                    poll_interval = base_interval
                    if hasattr(self._pool, "db_storage_dir"):
                        self._pool.db_storage_dir = db_dir
                    if hasattr(self._watcher, "media_root"):
                        self._watcher.media_root = db_dir.parent

                if pid is not None and db_dir is not None:
                    extractor = KeyExtractor(db_storage_dir=db_dir, keys_cache_path=self._keys_cache_path)
                    cached = extractor.load_cached_keys()
                    if cached and not known_keys:
                        known_keys.update(cached)
                        self._apply_keys(known_keys)

                    extracted = await loop.run_in_executor(None, extractor.extract_for_pid, pid)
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

    async def _auth_poll_loop(self) -> None:
        from wechat_box.atspi_tree import detect_logout_reason

        last_signature: tuple[str, str, str, str] | None = None
        while not self._stop_event.is_set():
            if not self.voip.has_active_call:
                try:
                    running = self.supervisor.is_wechat_running
                    root = await asyncio.to_thread(self.atspi.get_wechat_root) if running else None
                    state = detect_login_state(root, running)
                    logout_reason = detect_logout_reason(root)
                    wxid = str(getattr(self._watcher, "self_wxid", "") or "")
                    nickname = str(getattr(self._watcher, "self_nickname", "") or "")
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
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.config.auth_poll_interval)

    async def start(self) -> None:
        await self.supervisor.start()
        await self.server.start()
        await self.voip.start()
        self._bg_tasks = [
            asyncio.create_task(self._key_extraction_loop(), name="key-extractor"),
            asyncio.create_task(self._auth_poll_loop(), name="auth-poller"),
        ]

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


if __name__ == "__main__":
    main()
