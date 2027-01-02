"""Configuration loading (`.env`, `config.toml`, environment variables) and proxy parsing."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def parse_dotenv(path: Path) -> dict[str, str]:
    """Minimal `.env` parser (KEY=VALUE, ignoring comments & blank lines)."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        out[key] = val
    return out


def parse_proxy_url(proxy_url: str) -> tuple[Any, ...] | dict[str, Any] | None:
    """Convert `socks5://user:pass@host:port` or `http://host:port` to Telethon proxy dict."""
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme in ("socks5", "socks5h"):
        proxy_type = "socks5"
    elif scheme in ("socks4", "socks4a"):
        proxy_type = "socks4"
    elif scheme in ("http", "https"):
        proxy_type = "http"
    else:
        raise ValueError(f"Unsupported TG_PROXY scheme: {scheme!r}")
    if not parsed.hostname or not parsed.port:
        raise ValueError(f"Invalid TG_PROXY URL: {raw!r}")
    cfg: dict[str, Any] = {
        "proxy_type": proxy_type,
        "addr": parsed.hostname,
        "port": int(parsed.port),
        "rdns": True,
    }
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


@dataclass
class BridgeConfig:
    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_bot_token: str = ""
    tg_proxy: str = ""
    tg_transport: str = "mtproto"
    bot_api_base_url: str = "https://api.telegram.org"
    bot_api_max_upload_mb: int = 50
    bridge_mode: str = "groups"
    forum_chat: int | None = None
    main_forum_chat: int | None = None
    oa_forum_chat: int | None = None
    wechatd_sock: str = "/run/wxbridge/wechatd.sock"
    wechatd_url: str = ""
    wechatd_token: str = ""
    wechatd_token_file: str = "/run/wxbridge/token"
    wechatd_staging_dir: str = "/run/wxbridge/staging"
    data_dir: Path = Path("data")
    db_path: Path | None = None
    novnc_port: int = 6080
    log_level: str = "INFO"
    album_window_sec: float = 1.2
    tg_album_window_sec: float = 0.7
    tg_album_max_wait_sec: float = 2.5
    tg_forward_window_sec: float = 0.4
    tg_forward_max_wait_sec: float = 2.5
    group_create_min_interval_sec: float = 20.0
    outbox_max_age_sec: float = 24 * 3600
    outbox_max_items: int = 2000
    outbox_max_retries: int = 5
    outbox_base_backoff_sec: float = 2.0
    outbox_max_backoff_sec: float = 60.0
    outbox_poll_interval_sec: float = 1.0
    enrich_links: bool = False
    oa_forum_enabled: bool = True
    oa_cover_photo: bool = True
    voice_out_format: str = "m4a"
    native_voice_out: bool = True
    native_voice_max_sec: float = 120.0
    voice_stt_provider: str = "auto"
    stt_api_key: str = ""
    dashscope_api_key: str = ""
    voice_stt_model: str = ""
    voice_stt_base_url: str = ""
    voice_stt_button: bool = True
    voice_stt_auto: str = "off"
    voice_stt_language: str = ""
    voice_stt_prompt: str = ""
    voice_stt_enable_itn: bool = True
    voice_stt_timeout_sec: float = 60.0
    cf_account_id: str = ""
    cf_api_token: str = ""
    auto_revoke_on_delete: bool = True
    recall_notice_ttl_sec: float = 5.0
    moment_notice_ttl_sec: float = 3600.0
    title_direct: str = "{name}"
    title_group: str = "👥 {name}"
    skip_threads: tuple[str, ...] = ("weixin",)
    emoji_to_wechat: bool = False
    sticker_pack_auto: str = "off"
    sticker_pack_title_prefix: str = "微信表情"
    sticker_pack_emoji: str = "😊"
    render_image_cards: bool = False
    web_app_url: str = ""
    web_app_name: str = ""
    web_app_listen: str = "127.0.0.1:8780"
    auto_relogin: bool = False
    auto_relogin_delay_min_sec: float = 45.0
    auto_relogin_delay_max_sec: float = 180.0
    auto_relogin_timeout_sec: float = 60.0
    auto_relogin_cooldown_sec: float = 3600.0
    location_coord_system: str = "gcj02"
    location_reverse_geocode: bool = True
    location_map_link: bool = True
    tencent_map_key: str = ""
    amap_key: str = ""
    channels_video_inline: bool = True
    channels_max_inline_mb: int = 50
    xhs_media_inline: bool = True
    sync_wechat_mute: bool = True
    sync_read_to_tg: bool = True
    native_quote_reply: bool = True
    auto_replace_on_edit: bool = True
    pat_on_reaction: bool = True
    auto_fetch_self_images: bool = True
    auto_fetch_video_max_mb: float = 50.0
    auto_fetch_file_max_mb: float = 20.0
    transfer_chunk_size_kb: int = 512
    transfer_parallel_connections: int = 6
    inflight_send_wait_sec: float = 45.0
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def bot_only(self) -> bool:
        return self.tg_transport == "bot_api"

    @property
    def resolved_db_path(self) -> Path:
        return self.db_path if self.db_path is not None else (self.data_dir / "bridge.db")

    @property
    def bot_session_path(self) -> Path:
        return self.data_dir / "bot"

    @property
    def user_session_path(self) -> Path:
        return self.data_dir / "user"

    @property
    def transfer_part_size_bytes(self) -> int:
        return max(4096, min(512 * 1024, int(self.transfer_chunk_size_kb) * 1024))


def load_config(
    *,
    env: dict[str, str] | None = None,
    dotenv_path: Path | str | None = Path(".env"),
    toml_path: Path | str | None = Path("config.toml"),
) -> BridgeConfig:
    """Load `BridgeConfig` from optional `config.toml`, `.env`, and environment variables."""
    file_env = parse_dotenv(Path(dotenv_path)) if dotenv_path else {}
    merged_env = {**file_env, **(os.environ if env is None else env)}

    toml_data: dict[str, Any] = {}
    resolved_toml: Path | None = None
    if merged_env.get("WXBRIDGE_CONFIG"):
        resolved_toml = Path(merged_env["WXBRIDGE_CONFIG"])
    elif toml_path is not None:
        cand = Path(toml_path)
        if cand.is_file():
            resolved_toml = cand
        elif str(toml_path) == "config.toml":
            for sys_cand in (Path("/etc/wxbridge/config.toml"), Path("/etc/wxbridge/config.example.toml")):
                if sys_cand.is_file():
                    resolved_toml = sys_cand
                    break
    if resolved_toml and resolved_toml.is_file():
        try:
            with resolved_toml.open("rb") as fh:
                toml_data = tomllib.load(fh)
        except PermissionError as exc:
            has_env_creds = bool(str(merged_env.get("TG_BOT_TOKEN") or "").strip())
            if not has_env_creds:
                raise PermissionError(
                    f"Cannot read {resolved_toml} after privilege drop ({exc}). "
                    "Fix host permissions with: chgrp 10001 config.toml && chmod 640 config.toml"
                ) from exc
            import logging

            logging.getLogger(__name__).warning(
                "Config file %s is not readable by current user (%s); falling back to environment variables. "
                "Run `chgrp 10001 config.toml && chmod 640 config.toml` on the host to enable TOML settings.",
                resolved_toml,
                exc,
            )
    tg_sec = toml_data.get("telegram", {}) if isinstance(toml_data.get("telegram"), dict) else {}
    br_sec = toml_data.get("bridge", {}) if isinstance(toml_data.get("bridge"), dict) else {}
    wx_sec = toml_data.get("wechatd", {}) if isinstance(toml_data.get("wechatd"), dict) else {}
    wxb_sec = toml_data.get("wechat_box", {}) if isinstance(toml_data.get("wechat_box"), dict) else {}
    media_sec = toml_data.get("media", {}) if isinstance(toml_data.get("media"), dict) else {}
    ob_sec = toml_data.get("outbox", {}) if isinstance(toml_data.get("outbox"), dict) else {}
    transfer_sec = toml_data.get("transfer", {}) if isinstance(toml_data.get("transfer"), dict) else {}
    stt_sec = toml_data.get("stt", {}) if isinstance(toml_data.get("stt"), dict) else {}
    cf_sec = toml_data.get("cloudflare", {}) if isinstance(toml_data.get("cloudflare"), dict) else {}
    log_sec = toml_data.get("logging", {}) if isinstance(toml_data.get("logging"), dict) else {}

    def _first_val(*vals: Any) -> Any:
        for v in vals:
            if v not in (None, ""):
                return v
        return ""

    def _get(env_key: str, toml_val: Any = "", default: str = "") -> str:
        if env_key in merged_env and merged_env[env_key] != "":
            return merged_env[env_key]
        if toml_val not in (None, ""):
            return str(toml_val)
        return default

    raw_api_id = _get("TG_API_ID", tg_sec.get("api_id"), "").strip()
    api_hash = _get("TG_API_HASH", tg_sec.get("api_hash"), "").strip()
    bot_token = _get("TG_BOT_TOKEN", tg_sec.get("bot_token"), "").strip()
    if not bot_token:
        raise ValueError("TG_BOT_TOKEN is required.")

    raw_transport = str(tg_sec.get("transport") or "auto").strip().lower()
    if raw_transport not in ("auto", "bot_api", "mtproto"):
        raise ValueError(f"[telegram].transport must be 'auto', 'bot_api', or 'mtproto', got {raw_transport!r}")

    parsed_api_id = 0
    if raw_api_id:
        try:
            parsed_api_id = int(raw_api_id)
        except ValueError as exc:
            raise ValueError(f"TG_API_ID must be an integer, got {raw_api_id!r}") from exc
        if parsed_api_id < 0:
            raise ValueError(f"TG_API_ID must be a positive integer, got {parsed_api_id}")

    has_id = parsed_api_id > 0
    has_hash = bool(api_hash)

    if raw_transport == "bot_api":
        resolved_transport = "bot_api"
        final_api_id = parsed_api_id if has_id else 0
        final_api_hash = api_hash
    elif raw_transport == "mtproto":
        if not (has_id and has_hash):
            raise ValueError("TG_API_ID and TG_API_HASH are both required when [telegram].transport = 'mtproto'.")
        resolved_transport = "mtproto"
        final_api_id = parsed_api_id
        final_api_hash = api_hash
    else:
        if has_id and has_hash:
            resolved_transport = "mtproto"
            final_api_id = parsed_api_id
            final_api_hash = api_hash
        elif not has_id and not has_hash:
            resolved_transport = "bot_api"
            final_api_id = 0
            final_api_hash = ""
        else:
            raise ValueError(
                "Partial Telegram credentials: provide both TG_API_ID and TG_API_HASH for MTProto mode, "
                "or leave both empty for pure HTTP Bot API mode."
            )

    raw_bot_api_url = str(tg_sec.get("bot_api_base_url") or "https://api.telegram.org").strip().rstrip("/")
    parsed_bot_url = urlparse(raw_bot_api_url)
    if (parsed_bot_url.scheme or "").lower() not in ("http", "https") or not parsed_bot_url.netloc:
        raise ValueError(
            f"[telegram].bot_api_base_url must be a valid http:// or https:// URL, got {raw_bot_api_url!r}"
        )

    raw_max_upload = tg_sec.get("bot_api_max_upload_mb")
    if raw_max_upload in (None, ""):
        bot_api_max_upload_mb = 50
    else:
        if isinstance(raw_max_upload, bool):
            raise ValueError(f"[telegram].bot_api_max_upload_mb must be an integer in 1..2000, got {raw_max_upload!r}")
        try:
            bot_api_max_upload_mb = int(str(raw_max_upload).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"[telegram].bot_api_max_upload_mb must be an integer in 1..2000, got {raw_max_upload!r}"
            ) from exc
        if not (1 <= bot_api_max_upload_mb <= 2000):
            raise ValueError(
                f"[telegram].bot_api_max_upload_mb must be between 1 and 2000 MB, got {bot_api_max_upload_mb}"
            )

    default_auto_mode = "topics" if resolved_transport == "bot_api" else "groups"
    raw_mode = _get("BRIDGE_MODE", br_sec.get("mode"), "auto").strip().lower()
    if raw_mode in ("groups", "topics"):
        mode = raw_mode
    else:
        mode = default_auto_mode

    def _parse_toml_forum_chat(key_name: str, raw_val: Any) -> int | None:
        if raw_val in (None, ""):
            return None
        if isinstance(raw_val, bool):
            raise ValueError(f"[bridge].{key_name} must be a negative Telegram supergroup ID, got {raw_val!r}")
        try:
            cid = int(str(raw_val).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"[bridge].{key_name} must be an integer supergroup ID, got {raw_val!r}") from exc
        if cid == 0:
            return None
        if cid > 0:
            raise ValueError(
                f"[bridge].{key_name} must be a negative Telegram supergroup ID (e.g. -100...), got {cid}"
            )
        return cid

    forum_chat_cfg = _parse_toml_forum_chat("forum_chat", br_sec.get("forum_chat"))
    main_forum_chat_cfg = _parse_toml_forum_chat("main_forum_chat", br_sec.get("main_forum_chat"))
    oa_forum_chat_cfg = _parse_toml_forum_chat("oa_forum_chat", br_sec.get("oa_forum_chat"))
    forum_pairs = (
        ("forum_chat", forum_chat_cfg, "main_forum_chat", main_forum_chat_cfg),
        ("forum_chat", forum_chat_cfg, "oa_forum_chat", oa_forum_chat_cfg),
        ("main_forum_chat", main_forum_chat_cfg, "oa_forum_chat", oa_forum_chat_cfg),
    )
    for k1, v1, k2, v2 in forum_pairs:
        if v1 is not None and v2 is not None and v1 == v2:
            raise ValueError(f"[bridge].{k2} ({v2}) cannot be identical to [bridge].{k1}")

    data_dir_raw = merged_env.get("BRIDGE_DATA_DIR") or merged_env.get("DATA_DIR") or str(br_sec.get("data_dir") or "data")
    db_path_raw = merged_env.get("BRIDGE_DB_PATH") or str(br_sec.get("db_path") or "")

    if "SKIP_THREADS" in merged_env:
        skip_threads = tuple(x.strip() for x in merged_env["SKIP_THREADS"].split(",") if x.strip())
    elif isinstance(br_sec.get("skip_threads"), list):
        skip_threads = tuple(str(x).strip() for x in br_sec["skip_threads"] if str(x).strip())
    else:
        skip_threads = ("weixin",)

    sticker_auto = _get("STICKER_PACK_AUTO", br_sec.get("sticker_pack_auto"), "off").strip().lower()
    if sticker_auto not in ("off", "direct", "all"):
        sticker_auto = "off"

    from .stt import normalize_stt_provider_name

    raw_stt_provider = _get(
        "VOICE_STT_PROVIDER",
        _first_val(stt_sec.get("provider"), br_sec.get("voice_stt_provider")),
        "auto",
    )
    voice_stt_provider = normalize_stt_provider_name(raw_stt_provider)

    raw_stt_base_url = (
        _get(
            "VOICE_STT_BASE_URL",
            _first_val(stt_sec.get("base_url"), br_sec.get("voice_stt_base_url")),
            "",
        )
        .strip()
        .rstrip("/")
    )
    if raw_stt_base_url:
        parsed_stt_url = urlparse(raw_stt_base_url)
        if (parsed_stt_url.scheme or "").lower() not in ("http", "https") or not parsed_stt_url.netloc:
            raise ValueError(
                f"[stt].base_url must be a valid http:// or https:// URL, got {raw_stt_base_url!r}"
            )

    voice_stt_auto_raw = (
        _get(
            "VOICE_STT_AUTO",
            _first_val(stt_sec.get("auto"), br_sec.get("voice_stt_auto"), media_sec.get("voice_stt_auto")),
            "non_muted",
        )
        .strip()
        .lower()
    )
    if voice_stt_auto_raw in ("off", "direct", "non_muted", "all"):
        voice_stt_auto = voice_stt_auto_raw
    elif voice_stt_auto_raw in ("1", "true", "yes", "on"):
        voice_stt_auto = "all"
    else:
        voice_stt_auto = "off"

    return BridgeConfig(
        tg_api_id=final_api_id,
        tg_api_hash=final_api_hash,
        tg_bot_token=bot_token,
        tg_proxy=_get("TG_PROXY", tg_sec.get("proxy"), ""),
        tg_transport=resolved_transport,
        bot_api_base_url=raw_bot_api_url,
        bot_api_max_upload_mb=bot_api_max_upload_mb,
        bridge_mode=mode,
        forum_chat=forum_chat_cfg,
        main_forum_chat=main_forum_chat_cfg,
        oa_forum_chat=oa_forum_chat_cfg,
        wechatd_sock=_get("WECHATD_SOCK", _first_val(wx_sec.get("sock"), wxb_sec.get("sock_path")), "/run/wxbridge/wechatd.sock"),
        wechatd_url=_get("WECHATD_URL", wx_sec.get("url"), ""),
        wechatd_token=_get("WECHATD_TOKEN", wx_sec.get("token"), ""),
        wechatd_token_file=_get(
            "WECHATD_TOKEN_FILE",
            _first_val(wx_sec.get("token_file"), wxb_sec.get("token_file")),
            "/run/wxbridge/token",
        ),
        wechatd_staging_dir=_get(
            "WECHATD_STAGING_DIR",
            _first_val(wx_sec.get("staging_dir"), wxb_sec.get("staging_dir")),
            "/run/wxbridge/staging",
        ),
        data_dir=Path(data_dir_raw),
        db_path=Path(db_path_raw) if db_path_raw else None,
        novnc_port=int(_get("NOVNC_PORT", br_sec.get("novnc_port"), "6080")),
        log_level=_get("LOG_LEVEL", _first_val(log_sec.get("level"), br_sec.get("log_level")), "INFO").upper(),
        album_window_sec=float(
            _get("ALBUM_WINDOW_SEC", _first_val(br_sec.get("album_window_sec"), br_sec.get("album_debounce_s")), "1.2")
        ),
        tg_album_window_sec=float(
            _get(
                "TG_ALBUM_WINDOW_SEC",
                _first_val(br_sec.get("tg_album_window_sec"), br_sec.get("tg_album_debounce_s")),
                "0.7",
            )
        ),
        tg_album_max_wait_sec=float(
            _get(
                "TG_ALBUM_MAX_WAIT_SEC",
                _first_val(br_sec.get("tg_album_max_wait_sec"), br_sec.get("tg_album_max_wait_s")),
                "2.5",
            )
        ),
        tg_forward_window_sec=float(
            _get(
                "TG_FORWARD_WINDOW_SEC",
                _first_val(br_sec.get("tg_forward_window_sec"), br_sec.get("tg_forward_debounce_s")),
                "0.4",
            )
        ),
        tg_forward_max_wait_sec=float(
            _get(
                "TG_FORWARD_MAX_WAIT_SEC",
                _first_val(br_sec.get("tg_forward_max_wait_sec"), br_sec.get("tg_forward_max_wait_s")),
                "2.5",
            )
        ),
        group_create_min_interval_sec=float(
            _get("GROUP_CREATE_MIN_INTERVAL_SEC", br_sec.get("group_create_min_interval_sec"), "20.0")
        ),
        outbox_max_age_sec=float(_get("OUTBOX_MAX_AGE_SEC", ob_sec.get("max_age_sec"), str(24 * 3600))),
        outbox_max_items=int(_get("OUTBOX_MAX_ITEMS", ob_sec.get("max_items"), "2000")),
        outbox_max_retries=int(_get("OUTBOX_MAX_RETRIES", ob_sec.get("max_retries"), "5")),
        outbox_base_backoff_sec=float(_get("OUTBOX_BASE_BACKOFF_SEC", ob_sec.get("base_backoff_s"), "2.0")),
        outbox_max_backoff_sec=float(_get("OUTBOX_MAX_BACKOFF_SEC", ob_sec.get("max_backoff_s"), "60.0")),
        outbox_poll_interval_sec=float(_get("OUTBOX_POLL_INTERVAL_SEC", ob_sec.get("poll_interval_s"), "1.0")),
        enrich_links=_get("ENRICH_LINKS", br_sec.get("enrich_links"), "0").lower() in ("1", "true", "yes", "on"),
        oa_forum_enabled=_get("OA_FORUM_ENABLED", br_sec.get("oa_forum_enabled"), "1").lower()
        in ("1", "true", "yes", "on"),
        oa_cover_photo=_get("OA_COVER_PHOTO", br_sec.get("oa_cover_photo"), "1").lower() in ("1", "true", "yes", "on"),
        voice_out_format=_get("VOICE_OUT_FORMAT", br_sec.get("voice_out_format"), "m4a").lower(),
        native_voice_out=_get(
            "NATIVE_VOICE_OUT",
            _first_val(media_sec.get("native_voice_out"), br_sec.get("native_voice_out")),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        native_voice_max_sec=float(
            _get(
                "NATIVE_VOICE_MAX_SEC",
                _first_val(media_sec.get("native_voice_max_s"), br_sec.get("native_voice_max_sec")),
                "120.0",
            )
        ),
        voice_stt_provider=voice_stt_provider,
        stt_api_key=_get("STT_API_KEY", stt_sec.get("api_key"), "").strip(),
        dashscope_api_key=_get("DASHSCOPE_API_KEY", "", "").strip(),
        voice_stt_model=_get(
            "VOICE_STT_MODEL",
            _first_val(stt_sec.get("model"), br_sec.get("voice_stt_model")),
            "",
        ).strip(),
        voice_stt_base_url=raw_stt_base_url,
        voice_stt_button=_get(
            "VOICE_STT_BUTTON",
            _first_val(stt_sec.get("button"), br_sec.get("voice_stt_button"), media_sec.get("voice_stt_button")),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        voice_stt_auto=voice_stt_auto,
        voice_stt_language=_get(
            "VOICE_STT_LANGUAGE",
            _first_val(stt_sec.get("language"), br_sec.get("voice_stt_language"), media_sec.get("voice_stt_language")),
            "",
        ).strip(),
        voice_stt_prompt=_get(
            "VOICE_STT_PROMPT",
            _first_val(stt_sec.get("prompt"), br_sec.get("voice_stt_prompt"), media_sec.get("voice_stt_prompt")),
            "",
        ).strip(),
        voice_stt_enable_itn=_get(
            "VOICE_STT_ENABLE_ITN",
            _first_val(stt_sec.get("enable_itn"), br_sec.get("voice_stt_enable_itn")),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        voice_stt_timeout_sec=max(
            5.0,
            float(
                _get(
                    "VOICE_STT_TIMEOUT_SEC",
                    _first_val(
                        stt_sec.get("timeout_sec"),
                        stt_sec.get("timeout_s"),
                        br_sec.get("voice_stt_timeout_sec"),
                    ),
                    "60.0",
                )
            ),
        ),
        cf_account_id=_get(
            "CF_ACCOUNT_ID",
            _first_val(cf_sec.get("account_id"), br_sec.get("cf_account_id")),
            "",
        ).strip(),
        cf_api_token=_get(
            "CF_API_TOKEN",
            _first_val(cf_sec.get("api_token"), br_sec.get("cf_api_token")),
            "",
        ).strip(),
        auto_fetch_self_images=_get(
            "MEDIA_AUTO_FETCH_SELF_IMAGES",
            _first_val(
                merged_env.get("AUTO_FETCH_SELF_IMAGES"),
                media_sec.get("auto_fetch_self_images"),
                br_sec.get("auto_fetch_self_images"),
            ),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        auto_fetch_video_max_mb=max(
            0.0,
            float(
                _get(
                    "MEDIA_AUTO_FETCH_VIDEO_MAX_MB",
                    _first_val(
                        merged_env.get("AUTO_FETCH_VIDEO_MAX_MB"),
                        media_sec.get("auto_fetch_video_max_mb"),
                        br_sec.get("auto_fetch_video_max_mb"),
                    ),
                    "50.0",
                )
            ),
        ),
        auto_fetch_file_max_mb=max(
            0.0,
            float(
                _get(
                    "MEDIA_AUTO_FETCH_FILE_MAX_MB",
                    _first_val(
                        merged_env.get("AUTO_FETCH_FILE_MAX_MB"),
                        media_sec.get("auto_fetch_file_max_mb"),
                        br_sec.get("auto_fetch_file_max_mb"),
                    ),
                    "20.0",
                )
            ),
        ),
        auto_revoke_on_delete=_get(
            "AUTO_REVOKE_ON_DELETE",
            br_sec.get("auto_revoke_on_delete"),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        recall_notice_ttl_sec=float(
            _get(
                "RECALL_NOTICE_TTL_SEC",
                _first_val(br_sec.get("recall_notice_ttl_s"), br_sec.get("recall_notice_ttl_sec")),
                "5.0",
            )
        ),
        moment_notice_ttl_sec=float(
            _get(
                "MOMENT_NOTICE_TTL_SEC",
                _first_val(
                    merged_env.get("MOMENT_NOTICE_TTL"),
                    br_sec.get("moment_notice_ttl_s"),
                    br_sec.get("moment_notice_ttl_sec"),
                ),
                "3600.0",
            )
        ),
        title_direct=_get("TITLE_DIRECT", br_sec.get("title_direct"), "{name}") or "{name}",
        title_group=_get("TITLE_GROUP", br_sec.get("title_group"), "👥 {name}") or "👥 {name}",
        skip_threads=skip_threads,
        emoji_to_wechat=_get("EMOJI_TO_WECHAT", br_sec.get("emoji_to_wechat"), "0").lower()
        in ("1", "true", "yes", "on"),
        sticker_pack_auto=sticker_auto,
        sticker_pack_title_prefix=_get("STICKER_PACK_TITLE_PREFIX", br_sec.get("sticker_pack_title_prefix"), "微信表情")
        or "微信表情",
        sticker_pack_emoji=_get("STICKER_PACK_EMOJI", br_sec.get("sticker_pack_emoji"), "😊") or "😊",
        render_image_cards=_get("RENDER_IMAGE_CARDS", br_sec.get("render_image_cards"), "1").lower()
        in ("1", "true", "yes", "on"),
        web_app_url=_get(
            "WEB_APP_URL",
            _first_val(merged_env.get("READER_URL"), br_sec.get("web_app_url"), br_sec.get("reader_url")),
            "",
        ).strip(),
        web_app_name=_get("WEB_APP_NAME", br_sec.get("web_app_name"), "").strip(),
        web_app_listen=(
            _get(
                "WEB_APP_LISTEN",
                _first_val(merged_env.get("READER_LISTEN"), br_sec.get("web_app_listen"), br_sec.get("reader_listen")),
                "127.0.0.1:8780",
            ).strip()
            or "127.0.0.1:8780"
        ),
        auto_relogin=_get("AUTO_RELOGIN", br_sec.get("auto_relogin"), "0").lower()
        in ("1", "true", "yes", "on"),
        auto_relogin_delay_min_sec=float(
            _get(
                "AUTO_RELOGIN_DELAY_MIN",
                _first_val(br_sec.get("auto_relogin_delay_min"), br_sec.get("auto_relogin_delay_min_s")),
                "45.0",
            )
        ),
        auto_relogin_delay_max_sec=float(
            _get(
                "AUTO_RELOGIN_DELAY_MAX",
                _first_val(br_sec.get("auto_relogin_delay_max"), br_sec.get("auto_relogin_delay_max_s")),
                "180.0",
            )
        ),
        auto_relogin_timeout_sec=float(
            _get(
                "AUTO_RELOGIN_TIMEOUT_SEC",
                _first_val(
                    br_sec.get("auto_relogin_timeout_seconds"),
                    br_sec.get("auto_relogin_timeout_s"),
                    br_sec.get("auto_relogin_timeout_sec"),
                ),
                "60.0",
            )
        ),
        auto_relogin_cooldown_sec=float(
            _get(
                "AUTO_RELOGIN_COOLDOWN_SEC",
                _first_val(
                    br_sec.get("auto_relogin_cooldown_seconds"),
                    br_sec.get("auto_relogin_cooldown_s"),
                    br_sec.get("auto_relogin_cooldown_sec"),
                ),
                "3600.0",
            )
        ),
        location_coord_system=(
            "wgs84"
            if _get("LOCATION_COORD_SYSTEM", br_sec.get("location_coord_system"), "gcj02").strip().lower() == "wgs84"
            else "gcj02"
        ),
        location_reverse_geocode=_get(
            "LOCATION_REVERSE_GEOCODE",
            br_sec.get("location_reverse_geocode"),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        location_map_link=_get(
            "LOCATION_MAP_LINK",
            br_sec.get("location_map_link"),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        tencent_map_key=_get("TENCENT_MAP_KEY", br_sec.get("tencent_map_key"), "").strip(),
        amap_key=_get("AMAP_KEY", br_sec.get("amap_key"), "").strip(),
        channels_video_inline=_get(
            "CHANNELS_VIDEO_INLINE",
            _first_val(br_sec.get("channels_video_inline"), media_sec.get("channels_video_inline")),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        channels_max_inline_mb=int(
            _get(
                "CHANNELS_MAX_INLINE_MB",
                _first_val(br_sec.get("channels_max_inline_mb"), media_sec.get("channels_max_inline_mb")),
                "50",
            )
        ),
        xhs_media_inline=_get(
            "XHS_MEDIA_INLINE",
            _first_val(br_sec.get("xhs_media_inline"), media_sec.get("xhs_media_inline")),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        sync_wechat_mute=_get(
            "SYNC_WECHAT_MUTE",
            br_sec.get("sync_wechat_mute"),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        sync_read_to_tg=_get(
            "SYNC_READ_TO_TG",
            br_sec.get("sync_read_to_tg"),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        native_quote_reply=_get(
            "NATIVE_QUOTE_REPLY",
            br_sec.get("native_quote_reply"),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        auto_replace_on_edit=_get(
            "AUTO_REPLACE_ON_EDIT",
            br_sec.get("auto_replace_on_edit"),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        pat_on_reaction=_get(
            "PAT_ON_REACTION",
            br_sec.get("pat_on_reaction"),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
        transfer_chunk_size_kb=max(
            4,
            min(
                512,
                int(_get("TRANSFER_CHUNK_SIZE_KB", transfer_sec.get("chunk_size_kb"), "512")),
            ),
        ),
        transfer_parallel_connections=max(
            1,
            min(
                8,
                int(_get("TRANSFER_PARALLEL_CONNECTIONS", transfer_sec.get("parallel_connections"), "6")),
            ),
        ),
        inflight_send_wait_sec=max(
            5.0,
            float(_get("INFLIGHT_SEND_WAIT_SEC", br_sec.get("inflight_send_wait_sec"), "45.0")),
        ),
    )
