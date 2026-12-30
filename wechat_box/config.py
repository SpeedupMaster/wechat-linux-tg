"""Configuration loading, bearer token resolution, and db_storage discovery for wechat_box."""

from __future__ import annotations

import contextlib
import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wechat_box.process import DEFAULT_BYPASS_CIDRS

logger = logging.getLogger("wechat_box")

DEFAULT_MEDIA_WAIT_BACKOFF_S: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 6.0)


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
    jitter_min_ms: float = 25.0
    jitter_max_ms: float = 55.0
    switch_settle_sec: float = 0.22
    mention_settle_sec: float = 0.25
    strict_title_verify: bool = True
    title_verify_retries: int = 3
    title_verify_interval_ms: float = 200.0
    db_confirm_timeout: float = 12.0
    send_timeout_s: float = 30.0
    media_wait_timeout: float = 15.0
    media_original_grace_s: float = 0.0
    wait_backoff_s: tuple[float, ...] = DEFAULT_MEDIA_WAIT_BACKOFF_S
    wal_poll_interval: float = 0.5
    start_from_high_watermark: bool = True
    event_ring_capacity: int = 10000
    auth_poll_interval: float = 2.0
    key_poll_interval: float = 3.0
    voip_poll_interval: float = 0.4
    voip_video_quality: str = "360p"
    voip_auto_orientation: bool = True
    voip_uplink_fit: str = "auto"
    voip_uplink_orientation: str = "portrait"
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


def _parse_float_tuple(val: Any, *, default: tuple[float, ...]) -> tuple[float, ...]:
    if isinstance(val, (list, tuple)):
        parsed: list[float] = []
        for item in val:
            with contextlib.suppress(TypeError, ValueError):
                f = float(item)
                if f >= 0:
                    parsed.append(f)
        return tuple(parsed) if parsed else default
    raw = str(val if val is not None else "").strip()
    if not raw:
        return default
    parsed = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        with contextlib.suppress(ValueError):
            f = float(s)
            if f >= 0:
                parsed.append(f)
    return tuple(parsed) if parsed else default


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

    wechat_home = Path(source.get("WECHAT_HOME", str(box_cfg.get("wechat_home") or "/var/lib/wechat")))
    db_keys_raw = source.get("WECHATD_DB_KEYS_PATH", str(box_cfg.get("db_keys_path") or "")).strip()
    db_keys_path = Path(db_keys_raw) if db_keys_raw else (wechat_home / "db_keys.json")

    jitter_min = float(
        source.get("UI_JITTER_MIN_MS", _pick_first(ui_cfg, ("min_jitter_ms", "jitter_min_ms"), 25.0))
    )
    jitter_max = float(
        source.get("UI_JITTER_MAX_MS", _pick_first(ui_cfg, ("max_jitter_ms", "jitter_max_ms"), 55.0))
    )
    switch_settle_sec = float(_pick_first(ui_cfg, ("search_wait_ms",), 220.0)) / 1000.0
    mention_settle_sec = float(_pick_first(ui_cfg, ("mention_popup_wait_ms",), 250.0)) / 1000.0
    strict_title_verify = _parse_bool(
        source.get("UI_STRICT_TITLE_VERIFY", _pick_first(ui_cfg, ("strict_title_verify",), True)),
        default=True,
    )
    title_verify_retries = max(
        1,
        int(source.get("UI_TITLE_VERIFY_RETRIES", _pick_first(ui_cfg, ("title_verify_retries",), 3))),
    )
    title_verify_interval_ms = max(
        0.0,
        float(
            source.get(
                "UI_TITLE_VERIFY_INTERVAL_MS",
                _pick_first(ui_cfg, ("title_verify_interval_ms",), 200.0),
            )
        ),
    )
    db_confirm_timeout = float(
        source.get(
            "UI_DB_CONFIRM_TIMEOUT",
            _pick_first(ui_cfg, ("db_confirm_timeout_s", "db_confirm_timeout"), 12.0),
        )
    )
    send_timeout_s = max(
        1.0,
        float(
            source.get(
                "UI_SEND_TIMEOUT_S",
                _pick_first(ui_cfg, ("send_timeout_s", "send_timeout"), 30.0),
            )
        ),
    )
    media_wait_timeout = float(
        source.get(
            "MEDIA_WAIT_TIMEOUT",
            _pick_first(media_cfg, ("max_wait_s", "wait_timeout"), 15.0),
        )
    )
    media_original_grace_s = max(
        0.0,
        float(
            source.get(
                "MEDIA_ORIGINAL_GRACE_S",
                _pick_first(media_cfg, ("original_grace_s", "media_original_grace_s"), 0.0),
            )
        ),
    )
    wait_backoff_s = _parse_float_tuple(
        source.get("MEDIA_WAIT_BACKOFF_S", _pick_first(media_cfg, ("wait_backoff_s",), DEFAULT_MEDIA_WAIT_BACKOFF_S)),
        default=DEFAULT_MEDIA_WAIT_BACKOFF_S,
    )
    wal_poll_interval = float(_pick_first(watcher_cfg, ("wal_poll_interval_s",), 0.5))
    start_from_high_watermark = _parse_bool(
        source.get(
            "WATCHER_START_FROM_HIGH_WATERMARK",
            _pick_first(watcher_cfg, ("start_from_high_watermark",), True),
        ),
        default=True,
    )
    event_ring_capacity = int(_pick_first(watcher_cfg, ("event_ring_capacity",), 10000))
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
    voip_uplink_fit_raw = str(
        source.get(
            "VOIP_UPLINK_FIT",
            _pick_first(
                media_cfg,
                ("voip_uplink_fit",),
                _pick_first(box_cfg, ("voip_uplink_fit",), bridge_cfg.get("voip_uplink_fit", "auto")),
            ),
        )
        or "auto"
    ).strip().lower()
    voip_uplink_fit = voip_uplink_fit_raw if voip_uplink_fit_raw in {"auto", "crop", "pad"} else "auto"
    voip_uplink_orientation_raw = str(
        source.get(
            "VOIP_UPLINK_ORIENTATION",
            _pick_first(
                media_cfg,
                ("voip_uplink_orientation",),
                _pick_first(
                    box_cfg,
                    ("voip_uplink_orientation",),
                    bridge_cfg.get("voip_uplink_orientation", "portrait"),
                ),
            ),
        )
        or "portrait"
    ).strip().lower()
    voip_uplink_orientation = "landscape" if voip_uplink_orientation_raw == "landscape" else "portrait"
    v4l2_device = str(source.get("WECHAT_V4L2_DEVICE", box_cfg.get("v4l2_device", "")) or "").strip()
    log_level = str(source.get("LOG_LEVEL") or log_cfg.get("level") or "INFO").upper()

    return DaemonConfig(
        display=source.get("DISPLAY", str(box_cfg.get("display") or ":1")),
        vnc_geometry=source.get("VNC_GEOMETRY", str(box_cfg.get("geometry") or "1280x800")),
        vnc_depth=int(source.get("VNC_DEPTH", "24")),
        novnc_host=source.get("NOVNC_HOST", "127.0.0.1"),
        novnc_port=int(source.get("NOVNC_PORT", "6080")),
        wechat_bin=source.get("WECHAT_BIN", str(box_cfg.get("wechat_bin") or "/opt/wechat/wechat")),
        wechat_home=wechat_home,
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
        strict_title_verify=strict_title_verify,
        title_verify_retries=title_verify_retries,
        title_verify_interval_ms=title_verify_interval_ms,
        db_confirm_timeout=db_confirm_timeout,
        send_timeout_s=send_timeout_s,
        media_wait_timeout=media_wait_timeout,
        media_original_grace_s=media_original_grace_s,
        wait_backoff_s=wait_backoff_s,
        wal_poll_interval=wal_poll_interval,
        start_from_high_watermark=start_from_high_watermark,
        event_ring_capacity=event_ring_capacity,
        voip_poll_interval=voip_poll_interval,
        voip_video_quality=voip_video_quality,
        voip_auto_orientation=voip_auto_orientation,
        voip_uplink_fit=voip_uplink_fit,
        voip_uplink_orientation=voip_uplink_orientation,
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


def _db_storage_freshness_key(db_dir: Path) -> tuple[int, int, str]:
    """Compute `(has_db_files, newest_mtime_ns, posix_path)` for multi-account selection."""
    newest_db_mtime = -1
    with contextlib.suppress(OSError):
        for pat in ("*.db", "*.db-wal"):
            for p in db_dir.rglob(pat):
                with contextlib.suppress(OSError):
                    if p.is_file():
                        mt = p.stat().st_mtime_ns
                        if mt > newest_db_mtime:
                            newest_db_mtime = mt
    if newest_db_mtime >= 0:
        return (1, newest_db_mtime, db_dir.as_posix())
    dir_mtime = 0
    with contextlib.suppress(OSError):
        dir_mtime = db_dir.stat().st_mtime_ns
    return (0, dir_mtime, db_dir.as_posix())


def discover_db_storage_dir(wechat_home: Path) -> Path | None:
    """Locate the most recently active WeChat 4.x `db_storage` directory under WECHAT_HOME.

    Selects the account directory with the newest `.db` / `.db-wal` modification timestamp
    rather than relying on alphabetical ordering.
    """
    bases = (
        wechat_home / "xwechat_files",
        wechat_home / "Documents" / "xwechat_files",
    )
    found: list[Path] = []
    seen: set[Path] = set()
    for base in bases:
        if not base.is_dir():
            continue
        with contextlib.suppress(OSError):
            for entry in sorted(base.iterdir()):
                if not entry.is_dir():
                    continue
                db_dir = entry / "db_storage"
                if db_dir.is_dir() and db_dir not in seen:
                    seen.add(db_dir)
                    found.append(db_dir)
                elif entry.name == "db_storage" and entry not in seen:
                    seen.add(entry)
                    found.append(entry)

    if not found:
        return None
    if len(found) == 1:
        return found[0]
    return max(found, key=_db_storage_freshness_key)
