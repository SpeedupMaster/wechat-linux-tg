"""Core bidirectional WeChat <-> Telegram MTProto bridge engine."""
from __future__ import annotations

import asyncio
import contextlib
import html
import io
import json
import logging
import os
import re
import secrets
import time
import tomllib
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from telethon import Button
from telethon.errors import FloodWaitError, RPCError
from telethon.tl import functions, types

from .calls import CallBridgeManager, TgP2PCallDriver
from .cards import (
    extract_text_link,
    identify_link_source,
    render_chat_history_card,
    render_contact_card,
    render_link_card,
    render_red_packet_card,
    render_transfer_card,
)
from .client import TargetMismatchError, VoiceUnavailableError, WeChatdClient, WeChatdError
from .commands import (
    GROUP_BOT_COMMANDS,
    PRIVATE_BOT_COMMANDS,
    CommandRouter,
)
from .emojis import convert_wechat_emojis
from .formatting import (
    build_location_venue,
    build_wechat_quote_prefix,
    chat_history_filename,
    convert_unicode_to_wechat_emojis,
    enrich_link_metadata,
    escape_html,
    fetch_link_cover_photo,
    format_call_record,
    format_channels_card,
    format_chat_history_summary,
    format_contact_card,
    format_favorite_note,
    format_group_announcement,
    format_group_note,
    format_link_card,
    format_location,
    format_location_sharing,
    format_mini_program_meta,
    format_oa_secondary_articles,
    format_pat,
    format_quote_blockquote,
    format_red_packet,
    format_revoke_notice,
    format_sender_header,
    format_split_bill,
    format_system,
    format_template_notification,
    format_text_message,
    format_transfer,
    render_chat_history_html,
)
from .forwards import (
    ForwardAggregator,
    ForwardEntry,
    extract_tg_fwd_info,
    extract_tg_media_uid,
    extract_tg_msg_date,
)
from .geocoding import ReverseGeocoder, format_outgoing_location_text
from .login import RELAY_NUMPAD_PREFIX, PairingGuard, TelegramLoginFlow, WeChatLoginFlow
from .media import (
    MediaConversionError,
    VoiceSendHook,
    animated_to_webm_sticker,
    is_static_image_document,
    normalize_avatar_jpeg,
    silk_to_opus,
    tg_sticker_to_png_or_gif,
    tg_voice_to_audio_file,
    tg_voice_to_wav_segments,
    wxgf_to_sticker,
)
from .moments import MomentsService
from .reader import ReaderServer
from .social import (
    SocialLinkFetcher,
    clean_tracking_url,
    is_bili_video_url,
    is_douyin_video_url,
    is_xhs_note_url,
)
from .sticker_packs import (
    StickerPackError,
    StickerPackManager,
    parse_addsticker_args,
)
from .store import Store
from .tgtransfer import download_file_fast, upload_file_fast

log = logging.getLogger(__name__)

# Telegram Forum Topic icon colors
TOPIC_COLOR_DIRECT = 0x6FB9F0
TOPIC_COLOR_GROUP = 0x8EEE98
TOPIC_COLOR_OFFICIAL = 0xCB86DB
PAY_CALLBACK_PREFIX = "wxpay:"
ALBUM_RETRY_CALLBACK_PREFIX = "wxmb:"
VOICE_STT_CALLBACK_PREFIX = "wxstt:"
MEDIA_FETCH_CALLBACK_PREFIX = "wxmf:"
FRIEND_REQ_CALLBACK_PREFIX = "wxfr:"

_TRANSIENT_ERRORS = (FloodWaitError, ConnectionError, TimeoutError, OSError)
_MENTION_RE = re.compile(r"@([^\s@]+)")
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _utf16_len_of_html(rendered_html: str) -> int:
    """Measure Telegram visible text length in UTF-16 code units after stripping HTML tags."""
    plain = html.unescape(_HTML_TAG_STRIP_RE.sub("", rendered_html or ""))
    return len(plain.encode("utf-16-le")) // 2


def _chunk_text_utf16(text: str, *, max_units: int = 3800) -> list[str]:
    """Split text into chunks whose UTF-16 code unit count never exceeds `max_units`."""
    if not text:
        return []
    chunks: list[str] = []
    cur: list[str] = []
    cur_units = 0
    for ch in text:
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        if cur and (cur_units + ch_units) > max_units:
            chunks.append("".join(cur))
            cur = [ch]
            cur_units = ch_units
        else:
            cur.append(ch)
            cur_units += ch_units
    if cur:
        chunks.append("".join(cur))
    return chunks
_ALL_MENTION_TOKENS = frozenset({"notify@all", "@all", "all"})
_GENERIC_LINK_TITLES = frozenset({"小红书笔记", "抖音视频", "哔哩哔哩视频", "快手作品", "分享链接"})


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


def _is_topic_deleted_error(exc: BaseException) -> bool:
    """Return True when Telegram reports that a Forum Topic was deleted or invalid."""
    cls_name = type(exc).__name__
    if cls_name == "TopicDeletedError":
        return True
    msg = str(getattr(exc, "message", "") or str(exc) or "").upper()
    if any(tok in msg for tok in ("TOPIC_DELETED", "TOPIC_ID_INVALID", "MESSAGE THREAD NOT FOUND")):
        return True
    return isinstance(exc, RPCError) and getattr(exc, "code", 0) == 400 and "TOPIC" in msg and "DELETED" in msg


@dataclass
class BridgeConfig:
    tg_api_id: int
    tg_api_hash: str
    tg_bot_token: str
    tg_proxy: str = ""
    bridge_mode: str = "groups"
    wechatd_sock: str = "/run/wxbridge/wechatd.sock"
    wechatd_url: str = ""
    wechatd_token: str = ""
    wechatd_token_file: str = "/run/wxbridge/token"
    wechatd_staging_dir: str = "/run/wxbridge/staging"
    data_dir: Path = Path("data")
    db_path: Path | None = None
    novnc_port: int = 6080
    log_level: str = "INFO"
    album_window_sec: float = 0.8
    tg_album_window_sec: float = 0.7
    tg_album_max_wait_sec: float = 2.5
    tg_forward_window_sec: float = 0.4
    tg_forward_max_wait_sec: float = 2.5
    group_create_min_interval_sec: float = 20.0
    outbox_max_age_sec: float = 24 * 3600
    outbox_max_items: int = 2000
    outbox_max_retries: int = 0
    outbox_base_backoff_sec: float = 2.0
    outbox_max_backoff_sec: float = 300.0
    outbox_poll_interval_sec: float = 5.0
    enrich_links: bool = False
    oa_cover_photo: bool = True
    voice_out_format: str = "m4a"
    native_voice_out: bool = True
    native_voice_max_sec: float = 120.0
    voice_stt_button: bool = True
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
    article_proxy: str = ""
    web_app_url: str = ""
    web_app_name: str = ""
    web_app_listen: str = "127.0.0.1:8780"
    call_ring_timeout_sec: int = 55
    voip_video_quality: str = "360p"
    voip_auto_orientation: bool = True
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
    sync_wechat_mute: bool = True
    sync_read_to_tg: bool = True
    native_quote_reply: bool = True
    auto_replace_on_edit: bool = True
    pat_on_reaction: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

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
    def relay_session_path(self) -> Path:
        return self.data_dir / "relay"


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
        with resolved_toml.open("rb") as fh:
            toml_data = tomllib.load(fh)
    tg_sec = toml_data.get("telegram", {}) if isinstance(toml_data.get("telegram"), dict) else {}
    br_sec = toml_data.get("bridge", {}) if isinstance(toml_data.get("bridge"), dict) else {}
    wx_sec = toml_data.get("wechatd", {}) if isinstance(toml_data.get("wechatd"), dict) else {}
    wxb_sec = toml_data.get("wechat_box", {}) if isinstance(toml_data.get("wechat_box"), dict) else {}
    media_sec = toml_data.get("media", {}) if isinstance(toml_data.get("media"), dict) else {}
    ob_sec = toml_data.get("outbox", {}) if isinstance(toml_data.get("outbox"), dict) else {}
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

    raw_api_id = _get("TG_API_ID", tg_sec.get("api_id"), "")
    api_hash = _get("TG_API_HASH", tg_sec.get("api_hash"), "")
    bot_token = _get("TG_BOT_TOKEN", tg_sec.get("bot_token"), "")
    if not raw_api_id or not api_hash or not bot_token:
        raise ValueError("TG_API_ID, TG_API_HASH, and TG_BOT_TOKEN are all required (Telethon MTProto mode).")

    mode = _get("BRIDGE_MODE", br_sec.get("mode"), "groups").strip().lower()
    if mode not in ("groups", "topics"):
        mode = "groups"

    data_dir_raw = merged_env.get("BRIDGE_DATA_DIR") or merged_env.get("DATA_DIR") or str(br_sec.get("data_dir") or "data")
    db_path_raw = merged_env.get("BRIDGE_DB_PATH") or str(br_sec.get("db_path") or "")

    # skip_threads: env comma-separated or TOML list
    if "SKIP_THREADS" in merged_env:
        skip_threads = tuple(x.strip() for x in merged_env["SKIP_THREADS"].split(",") if x.strip())
    elif isinstance(br_sec.get("skip_threads"), list):
        skip_threads = tuple(str(x).strip() for x in br_sec["skip_threads"] if str(x).strip())
    else:
        skip_threads = ("weixin",)

    sticker_auto = _get("STICKER_PACK_AUTO", br_sec.get("sticker_pack_auto"), "off").strip().lower()
    if sticker_auto not in ("off", "direct", "all"):
        sticker_auto = "off"

    return BridgeConfig(
        tg_api_id=int(raw_api_id),
        tg_api_hash=api_hash,
        tg_bot_token=bot_token,
        tg_proxy=_get("TG_PROXY", tg_sec.get("proxy"), ""),
        bridge_mode=mode,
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
            _get("ALBUM_WINDOW_SEC", _first_val(br_sec.get("album_window_sec"), br_sec.get("album_debounce_s")), "0.8")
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
        outbox_max_retries=int(_get("OUTBOX_MAX_RETRIES", ob_sec.get("max_retries"), "0")),
        outbox_base_backoff_sec=float(_get("OUTBOX_BASE_BACKOFF_SEC", ob_sec.get("base_backoff_s"), "2.0")),
        outbox_max_backoff_sec=float(_get("OUTBOX_MAX_BACKOFF_SEC", ob_sec.get("max_backoff_s"), "300.0")),
        outbox_poll_interval_sec=float(_get("OUTBOX_POLL_INTERVAL_SEC", ob_sec.get("poll_interval_s"), "5.0")),
        enrich_links=_get("ENRICH_LINKS", br_sec.get("enrich_links"), "0").lower() in ("1", "true", "yes", "on"),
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
        voice_stt_button=_get(
            "VOICE_STT_BUTTON",
            _first_val(br_sec.get("voice_stt_button"), media_sec.get("voice_stt_button")),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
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
        article_proxy=_get("ARTICLE_PROXY", br_sec.get("article_proxy"), "").strip(),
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
        call_ring_timeout_sec=int(
            _get(
                "CALL_RING_TIMEOUT_SEC",
                _first_val(br_sec.get("call_ring_timeout_s"), br_sec.get("call_ring_timeout_sec")),
                "55",
            )
        ),
        voip_video_quality=(
            _get(
                "VOIP_VIDEO_QUALITY",
                _first_val(
                    media_sec.get("voip_video_quality"),
                    br_sec.get("voip_video_quality"),
                    wxb_sec.get("voip_video_quality"),
                ),
                "360p",
            ).strip()
            or "360p"
        ),
        voip_auto_orientation=_get(
            "VOIP_VIDEO_AUTO_ORIENTATION",
            _first_val(
                media_sec.get("voip_video_auto_orientation"),
                br_sec.get("voip_video_auto_orientation"),
                wxb_sec.get("voip_video_auto_orientation"),
            ),
            "1",
        ).lower()
        in ("1", "true", "yes", "on"),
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
    )


@dataclass
class _AlbumBuffer:
    thread_id: str
    tg_chat: int
    tg_topic: int
    items: list[dict[str, Any]] = field(default_factory=list)
    task: asyncio.Task[Any] | None = None


@dataclass
class _TgOutAlbumEntry:
    tg_msg_id: int
    side: str
    media_kind: str
    media_bytes: bytes | None = None
    download_fn: Callable[[], Awaitable[bytes]] | None = None
    media_filename: str = ""
    media_mime: str = ""
    text: str = ""
    reply_to_msg_id: int | None = None
    reply_sender_name: str = ""
    reply_text: str = ""


@dataclass
class _TgOutAlbumBuffer:
    grouped_id: str
    thread_id: str
    tg_chat: int
    tg_topic: int
    started_at: float
    items: list[_TgOutAlbumEntry] = field(default_factory=list)
    task: asyncio.Task[Any] | None = None


class BridgeCore:
    """Orchestrates WeChat SSE consumption, routing, deduplication, media, albums, outbox, and TG -> WeChat."""

    def __init__(
        self,
        config: BridgeConfig,
        store: Store,
        wechat: WeChatdClient,
        bot: Any,
        user: Any | None = None,
        *,
        relay: Any | None = None,
        user_authorized: bool | None = None,
        relay_authorized: bool | None = None,
        call_driver: TgP2PCallDriver | None = None,
        voice_send_hook: VoiceSendHook | None = None,
        pilk_module: Any = None,
        ffmpeg_bin: str = "ffmpeg",
        link_http_client: httpx.AsyncClient | None = None,
        sticker_pack_manager: StickerPackManager | None = None,
        geocoder: ReverseGeocoder | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.wechat = wechat
        self.bot = bot
        self.user = user
        self.relay = relay
        self.user_authorized: bool | None = user_authorized
        self.relay_authorized: bool | None = relay_authorized
        self.voice_send_hook = voice_send_hook
        self.pilk_module = pilk_module
        self.ffmpeg_bin = ffmpeg_bin
        self.link_http_client = link_http_client

        self.pairing = PairingGuard()
        self.tg_login = TelegramLoginFlow(user, bot, on_authorized=self._mark_user_authorized)
        self.calls = CallBridgeManager(
            self,
            driver=call_driver,
            ring_timeout_sec=config.call_ring_timeout_sec,
            video_quality=config.voip_video_quality,
            auto_orientation=config.voip_auto_orientation,
        )
        self.relay_login = TelegramLoginFlow(
            relay,
            bot,
            prefix=RELAY_NUMPAD_PREFIX,
            account_title="辅助通话 Telegram 小号",
            account_purpose="用于向你的主人账号拨打或接听原生单聊音视频电话",
            qr_retry_cmd="/login relay qr",
            on_authorized=self._mark_relay_authorized,
            validate_authorized=self.calls.validate_relay_not_owner,
        )
        self.wx_login = WeChatLoginFlow(wechat, bot, store, config=config)
        self.commands = CommandRouter(self)
        self.moments = MomentsService(self)
        self.forwards = ForwardAggregator(self)
        self.sticker_packs = sticker_pack_manager or StickerPackManager(
            store,
            bot_token=config.tg_bot_token,
            proxy=config.tg_proxy,
            ffmpeg_bin=ffmpeg_bin,
        )
        self.social = SocialLinkFetcher(
            store,
            article_proxy=config.article_proxy,
            http_client=link_http_client,
        )
        self.geocoder = geocoder or ReverseGeocoder(
            tencent_map_key=config.tencent_map_key,
            amap_key=config.amap_key,
            proxy=config.article_proxy or config.tg_proxy,
        )
        self.reader = ReaderServer(
            store,
            self.social,
            core=self,
            listen=config.web_app_listen,
            public_url=config.web_app_url,
            web_app_name=config.web_app_name,
        )

        # In-memory caches & concurrency guards
        self._contacts: dict[str, dict[str, Any]] = {}
        self._group_members_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._route_locks: dict[str, asyncio.Lock] = {}
        self._group_create_lock = asyncio.Lock()
        self._last_group_created_at: float = 0.0

        # In-flight TG -> WeChat send guards (prevents SSE echo before HTTP response returns)
        self._inflight_sends: dict[str, list[asyncio.Event]] = {}

        # Bounded dedupe cache for outgoing (tg_chat, tg_msg_id) seen by both `user` and `bot`
        self._handled_tg_msgs: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_tg_msgs_cap = 2000

        # Incoming WeChat media album aggregation buffers (thread_id -> _AlbumBuffer)
        self._album_buffers: dict[str, _AlbumBuffer] = {}

        # Outgoing Telegram media album aggregation buffers ((tg_chat, tg_topic) -> _TgOutAlbumBuffer)
        self._tg_out_albums: dict[tuple[int, int], _TgOutAlbumBuffer] = {}
        self._tg_out_album_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._tg_out_album_inflight: dict[tuple[int, int], asyncio.Task[Any]] = {}
        self._album_retries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._album_retries_cap = 24
        self._album_retry_inflight: set[str] = set()

        # Cached bot username/id for group invitation & sticker pack short_name
        self._bot_entity: Any = None
        self._bot_id: int | None = None

        # Recent text snippets for outgoing reply quote context: (tg_chat, tg_msg) -> (sender_name, text)
        self._msg_snippets: dict[tuple[int, int], tuple[str, str]] = {}

        # Tiny bounded cache of recent sticker bytes for instant `/addsticker`
        self._recent_stickers: OrderedDict[tuple[int, int], tuple[bytes, str]] = OrderedDict()
        self._recent_stickers_cap = 32

        # In-flight manual payment/red-packet callback tokens preventing double-tap races
        self._pay_inflight: set[str] = set()

        # Native WeChat voice-to-text (`📝 转文字`) state & bounded sender header cache
        self._voice_headers: OrderedDict[tuple[int, int], str] = OrderedDict()
        self._voice_headers_cap = 500
        self._stt_inflight: set[tuple[int, int]] = set()

        # Remote recall state (matching wechat-telegram-bridge UX)
        self._tg_recalls: set[tuple[str, str]] = set()
        self._recent_tg_recall_threads: dict[str, float] = {}
        self._handled_tg_deletes: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_recall_cmds: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_pat_cmds: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_reaction_pats: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_tg_edits: OrderedDict[tuple[int, int, str], None] = OrderedDict()
        self._outgoing_reply_ctx: OrderedDict[tuple[int, int], tuple[int | None, str, str]] = OrderedDict()
        self._media_fetch_inflight: set[tuple[int, int]] = set()
        self._unlanded_media_meta: OrderedDict[tuple[int, int], dict[str, str]] = OrderedDict()
        self._friend_req_inflight: set[str] = set()
        self._pending_friend_remark: dict[int, tuple[str, int, int]] = {}
        self._recent_tg_pats: dict[str, float] = {}
        self._notice_tasks: set[asyncio.Task[Any]] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        self._stop_event = asyncio.Event()

    def _mark_user_authorized(self) -> None:
        self.user_authorized = True

    def _mark_relay_authorized(self) -> None:
        self.relay_authorized = True
        task = asyncio.create_task(self.calls.ensure_driver_ready())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def start_pairing(self, *, bot_username: str = "") -> str:
        """Arm the one-time pairing guard when no owner is bound yet."""
        return self.pairing.start(
            bot_username=bot_username,
            reason=f"wechat-linux-tg has no owner yet (mode={self.mode}).",
        )

    async def register_bot_commands(self) -> bool:
        """Register scoped Telegram `/` command menus for private chats and groups/forums."""
        scopes = (
            (types.BotCommandScopeUsers(), PRIVATE_BOT_COMMANDS),
            (types.BotCommandScopeChats(), GROUP_BOT_COMMANDS),
        )
        custom_setter = getattr(self.bot, "set_bot_commands", None)
        if callable(custom_setter):
            await custom_setter(scopes)
            return True

        if not callable(self.bot):
            return False

        ok = True
        for scope, items in scopes:
            cmds = [types.BotCommand(command=cmd, description=desc) for cmd, desc in items]
            try:
                await self.bot(functions.bots.SetBotCommandsRequest(scope=scope, lang_code="", commands=cmds))
            except Exception as exc:
                ok = False
                log.warning("Could not set bot commands for %s: %s", type(scope).__name__, exc)
        return ok

    @property
    def mode(self) -> str:
        return self.store.get_mode(default=self.config.bridge_mode)

    @property
    def user_ready(self) -> bool:
        if self.user is None:
            return False
        if self.tg_login.session.stage == "done":
            return True
        if self.user_authorized is not None:
            return bool(self.user_authorized)
        fn = getattr(self.user, "is_connected", None)
        return bool(fn()) if callable(fn) else True

    @property
    def relay_ready(self) -> bool:
        if self.relay is None:
            return False
        if self.relay_login.session.stage == "done":
            return True
        if self.relay_authorized is not None:
            return bool(self.relay_authorized)
        fn = getattr(self.relay, "is_connected", None)
        return bool(fn()) if callable(fn) else True

    def is_skipped_thread(self, thread_id: str) -> bool:
        tid = (thread_id or "").strip()
        return bool(tid and tid in self.config.skip_threads)

    def _is_mentioned_me(self, data: dict[str, Any]) -> bool:
        if bool(data.get("is_sender")):
            return False
        thread_id = str(data.get("thread_id") or "").strip()
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        if not is_group:
            return False
        self_wxid = (self.store.get("self_wxid") or getattr(self.moments, "self_wxid", "") or "").strip()
        raw_mentions = data.get("mentions")
        if isinstance(raw_mentions, list):
            for item in raw_mentions:
                tok = str(item or "").strip()
                if not tok:
                    continue
                if tok.lower() in _ALL_MENTION_TOKENS:
                    return True
                if self_wxid and tok == self_wxid:
                    return True
        text = str(data.get("text") or "")
        if "@所有人" in text or "@All" in text:
            return True
        return False

    def _is_thread_muted(self, thread_id: str, data: dict[str, Any] | None = None) -> bool:
        if isinstance(data, dict) and data.get("is_muted") is not None:
            return bool(data["is_muted"])
        c = self._contacts.get(thread_id)
        return bool(c.get("is_muted")) if isinstance(c, dict) else False

    def _claim_tg_msg(self, tg_chat: int, tg_msg_id: int) -> bool:
        key = (int(tg_chat), int(tg_msg_id))
        if key in self._handled_tg_msgs:
            return False
        self._handled_tg_msgs[key] = None
        while len(self._handled_tg_msgs) > self._handled_tg_msgs_cap:
            self._handled_tg_msgs.popitem(last=False)
        return True

    def _route_lock(self, thread_id: str) -> asyncio.Lock:
        lock = self._route_locks.get(thread_id)
        if lock is None:
            lock = asyncio.Lock()
            self._route_locks[thread_id] = lock
        return lock

    # --- contact & member caches ------------------------------------------
    async def refresh_contacts(self) -> list[dict[str, Any]]:
        contacts = await self.wechat.contacts()
        for c in contacts:
            wxid = str(c.get("wxid") or "").strip()
            if wxid:
                self._contacts[wxid] = c
        return contacts

    async def refresh_contacts_if_empty(self) -> None:
        if not self._contacts:
            with contextlib.suppress(Exception):
                await self.refresh_contacts()

    def contact_display_name(self, wx_id: str, fallback: str = "") -> str:
        c = self._contacts.get(wx_id)
        if c:
            name = str(c.get("remark") or c.get("nickname") or c.get("alias") or wx_id).strip()
            if name:
                return name
        return fallback or wx_id

    def format_chat_title(self, wx_id: str, *, is_group: bool = False, fallback: str = "") -> str:
        name = self.contact_display_name(wx_id, fallback=fallback)
        tmpl = (self.config.title_group if is_group else self.config.title_direct) or "{name}"
        if is_group and name.startswith("👥") and tmpl.lstrip().startswith("👥"):
            return name
        rendered = tmpl.replace("{name}", name).strip()
        return rendered or name

    async def get_group_members(self, room_id: str, *, max_age_sec: float = 300.0) -> list[dict[str, Any]]:
        now = time.monotonic()
        cached = self._group_members_cache.get(room_id)
        if cached and (now - cached[0]) < max_age_sec:
            return cached[1]
        try:
            res = await self.wechat.group_members(room_id)
            members = list(res.get("members") or [])
            self._group_members_cache[room_id] = (now, members)
            return members
        except Exception:
            log.debug("Failed to fetch group members for %s", room_id, exc_info=True)
            return cached[1] if cached else []

    # --- routing: oaforum > topics / groups -------------------------------
    @staticmethod
    def is_official_account_thread(thread_id: str, event_data: dict[str, Any] | None = None) -> bool:
        if event_data and event_data.get("is_official_account"):
            return True
        return thread_id.startswith("gh_")

    def handle_chat_migration(self, old_chat_id: int, new_chat_id: int) -> bool:
        """Seamlessly migrate SQLite bindings, msgmap, and caches when a Basic Group upgrades to a Supergroup."""
        old_raw = int(old_chat_id)
        new_raw = int(new_chat_id)
        old_chat = old_raw if old_raw < 0 else -abs(old_raw)
        new_s = str(abs(new_raw))
        if str(new_raw).startswith("-100"):
            new_chat = new_raw
        else:
            new_chat = int(f"-100{new_s}")
        if old_chat == new_chat:
            return False

        self.store.migrate_chat(old_chat, new_chat)
        if self.store.forum_chat == old_chat:
            self.store.forum_chat = new_chat
        if self.store.oa_forum_chat == old_chat:
            self.store.oa_forum_chat = new_chat

        for (cid, mid), val in list(self._msg_snippets.items()):
            if cid == old_chat:
                self._msg_snippets[(new_chat, mid)] = val
                self._msg_snippets.pop((cid, mid), None)

        for (cid, mid), sval in list(self._recent_stickers.items()):
            if cid == old_chat:
                self._recent_stickers[(new_chat, mid)] = sval
                self._recent_stickers.pop((cid, mid), None)

        for (cid, mid), hval in list(self._voice_headers.items()):
            if cid == old_chat:
                self._voice_headers[(new_chat, mid)] = hval
                self._voice_headers.pop((cid, mid), None)

        log.info("Migrated upgraded Telegram group %s -> %s", old_chat, new_chat)
        return True

    async def resolve_target(
        self,
        thread_id: str,
        *,
        is_group: bool = False,
        is_official_account: bool = False,
        fallback_name: str = "",
    ) -> tuple[int, int]:
        """Resolve `(tg_chat, tg_topic)` for a WeChat `thread_id`, creating group/topic as needed.

        Priority:
        1. If `is_official_account` and `oa_forum_chat` is configured -> topic in `oa_forum_chat`
           (EVEN WHEN `mode == "groups"`!).
        2. If `mode == "topics"` -> existing topic/standalone group in `topics`, or create topic in `forum_chat`.
        3. If `mode == "groups"` -> existing chat in `threads`, or create Telegram Basic Group silently via `user`.
        """
        async with self._route_lock(thread_id):
            is_oa = is_official_account or thread_id.startswith("gh_")
            title = self.format_chat_title(thread_id, is_group=is_group, fallback=fallback_name)

            # 1. Official Account diversion to oa_forum_chat (active in BOTH groups & topics modes!)
            oa_forum = self.store.oa_forum_chat
            if is_oa and oa_forum:
                existing = self.store.topic_for_thread(thread_id)
                if existing and existing[0] == oa_forum and existing[1] > 0:
                    return existing
                topic_id = await self._create_forum_topic(oa_forum, title, icon_color=TOPIC_COLOR_OFFICIAL)
                self.store.link_topic(thread_id, oa_forum, topic_id, title)
                return oa_forum, topic_id

            # 2. Topics mode
            if self.mode == "topics":
                existing = self.store.topic_for_thread(thread_id)
                if existing:
                    return existing
                forum_chat = self.store.forum_chat
                if not forum_chat:
                    owner = self.store.owner
                    if owner:
                        return owner, 0
                    raise RuntimeError("topics mode requires /forum to be configured first")
                color = TOPIC_COLOR_OFFICIAL if is_oa else (TOPIC_COLOR_GROUP if is_group else TOPIC_COLOR_DIRECT)
                topic_id = await self._create_forum_topic(forum_chat, title, icon_color=color)
                self.store.link_topic(thread_id, forum_chat, topic_id, title)
                return forum_chat, topic_id

            # 3. Groups mode
            existing_chat = self.store.chat_for_thread(thread_id)
            if existing_chat is not None:
                return existing_chat, 0

            chat_id = await self._create_bridge_group(thread_id, title)
            self.store.link(thread_id, chat_id, title)
            return chat_id, 0

    async def _recreate_deleted_topic(
        self,
        thread_id: str,
        *,
        is_group: bool = False,
        is_official_account: bool = False,
        fallback_name: str = "",
    ) -> tuple[int, int]:
        """Unlink a deleted Telegram Forum Topic and create a replacement topic transparently."""
        self.store.unlink_topic(thread_id)
        return await self.resolve_target(
            thread_id,
            is_group=is_group,
            is_official_account=is_official_account,
            fallback_name=fallback_name,
        )

    async def _create_forum_topic(self, forum_chat: int, title: str, *, icon_color: int) -> int:
        clean_title = (title or "WeChat")[:128]
        creator = getattr(self.bot, "create_forum_topic", None)
        if callable(creator):
            res = await creator(forum_chat, title=clean_title, icon_color=icon_color)
            if isinstance(res, int):
                return res
            return int(getattr(res, "id", getattr(res, "top_message", 1)))

        updates = await self.bot(
            functions.channels.CreateForumTopicRequest(
                channel=forum_chat,
                title=clean_title,
                icon_color=icon_color,
            )
        )
        for upd in getattr(updates, "updates", []):
            msg = getattr(upd, "message", None)
            if msg is not None and getattr(msg, "id", None):
                return int(msg.id)
        top_id = getattr(updates, "id", None)
        if top_id:
            return int(top_id)
        raise RuntimeError(f"Could not determine created topic id in forum {forum_chat}")

    async def _ensure_bot_identity(self) -> Any:
        if self._bot_entity is None:
            me = await self.bot.get_me()
            self._bot_entity = me
            self._bot_id = getattr(me, "id", None)
        return self._bot_entity

    @staticmethod
    def _extract_created_chat(result: Any) -> Any:
        chats = getattr(result, "chats", None)
        if not chats:
            inner = getattr(result, "updates", None)
            chats = getattr(inner, "chats", None)
        return chats[0] if chats else None

    async def _create_bridge_group(self, thread_id: str, title: str) -> int:
        if self.user is None:
            raise RuntimeError("groups mode auto-creation requires an authenticated Telethon `user` client")

        async with self._group_create_lock:
            now = time.monotonic()
            wait = self.config.group_create_min_interval_sec - (now - self._last_group_created_at)
            if wait > 0:
                await asyncio.sleep(wait)

            clean_title = (title or thread_id)[:128]
            bot_me = await self._ensure_bot_identity()
            bot_ref = getattr(bot_me, "username", None) or bot_me

            # Support custom test helper OR real Telethon MTProto Basic Group creation
            helper = getattr(self.user, "create_bridge_group", None)
            if callable(helper):
                chat_id = int(await helper(clean_title, bot=bot_ref))
            else:
                bot_input = await self.user.get_input_entity(bot_ref)
                chat_id = 0
                try:
                    # Prefer Basic Group (CreateChatRequest) so we don't consume the 500 supergroup/channel quota!
                    created_basic = await self.user(
                        functions.messages.CreateChatRequest(
                            users=[bot_input],
                            title=clean_title,
                        )
                    )
                    basic_chat = self._extract_created_chat(created_basic)
                    if basic_chat is not None and getattr(basic_chat, "id", None):
                        raw_cid = abs(int(basic_chat.id))
                        chat_id = -raw_cid
                        with contextlib.suppress(Exception):
                            await self.user(
                                functions.messages.EditChatAdminRequest(
                                    chat_id=raw_cid,
                                    user_id=bot_input,
                                    is_admin=True,
                                )
                            )
                except Exception:
                    log.debug("CreateChatRequest failed for %s; falling back to supergroup", thread_id, exc_info=True)

                if chat_id == 0:
                    created = await self.user(
                        functions.channels.CreateChannelRequest(
                            title=clean_title,
                            about=f"WeChat bridge: {thread_id}",
                            megagroup=True,
                        )
                    )
                    channel = self._extract_created_chat(created)
                    chat_id = int(f"-100{channel.id}")
                    await self.user(functions.channels.InviteToChannelRequest(channel=channel, users=[bot_input]))
                    with contextlib.suppress(Exception):
                        await self.user(
                            functions.channels.EditAdminRequest(
                                channel=channel,
                                user_id=bot_input,
                                admin_rights=types.ChatAdminRights(
                                    change_info=True,
                                    post_messages=True,
                                    edit_messages=True,
                                    delete_messages=True,
                                    invite_users=True,
                                    pin_messages=True,
                                    manage_topics=True,
                                ),
                                rank="WeChat Bridge",
                            )
                        )

            self._last_group_created_at = time.monotonic()

        # Best-effort avatar sync from wechatd
        await self._sync_chat_avatar(chat_id, thread_id)
        return chat_id

    async def _fetch_contact_avatar_bytes(self, wx_id: str, fallback_url: str = "") -> bytes | None:
        clean_id = (wx_id or "").strip()
        if clean_id:
            with contextlib.suppress(Exception):
                raw_avatar = await self.wechat.avatar(clean_id)
                if raw_avatar:
                    return raw_avatar
        url = (fallback_url or str((self._contacts.get(clean_id) or {}).get("avatar_url") or "")).strip()
        if url.startswith(("http://", "https://")):
            cover_client = self.link_http_client or (self.social._ensure_http() if self.config.article_proxy else None)
            hit = await fetch_link_cover_photo(url, http_client=cover_client)
            if hit is not None:
                return hit[0]
        return None

    async def _sync_chat_avatar(self, chat_id: int, wx_id: str) -> bool:
        raw_avatar = await self._fetch_contact_avatar_bytes(wx_id)
        if not raw_avatar:
            return False
        try:
            jpeg_bytes = normalize_avatar_jpeg(raw_avatar)
        except Exception:
            jpeg_bytes = raw_avatar

        client = self.bot if hasattr(self.bot, "set_chat_photo") else (self.user or self.bot)
        helper = getattr(client, "set_chat_photo", None)
        if callable(helper):
            await helper(chat_id, jpeg_bytes)
            return True

        try:
            uploaded = await client.upload_file(jpeg_bytes, file_name="avatar.jpg")
            entity = await client.get_input_entity(chat_id)
            if isinstance(entity, types.InputPeerChannel):
                await client(
                    functions.channels.EditPhotoRequest(
                        channel=entity,
                        photo=types.InputChatUploadedPhoto(file=uploaded),
                    )
                )
            else:
                await client(
                    functions.messages.EditChatPhotoRequest(
                        chat_id=abs(int(chat_id)),
                        photo=types.InputChatUploadedPhoto(file=uploaded),
                    )
                )
            return True
        except Exception:
            log.debug("Failed to update photo for chat %s (%s)", chat_id, wx_id, exc_info=True)
            return False

    async def _edit_chat_title(self, chat_id: int, title: str, *, topic_id: int = 0) -> None:
        clean_title = title[:128]
        if topic_id > 0:
            helper = getattr(self.bot, "edit_forum_topic_title", None)
            if callable(helper):
                await helper(chat_id, topic_id, clean_title)
                return
            await self.bot(
                functions.channels.EditForumTopicRequest(
                    channel=chat_id,
                    topic_id=topic_id,
                    title=clean_title,
                )
            )
            return

        client = self.bot if hasattr(self.bot, "edit_chat_title") else (self.user or self.bot)
        helper = getattr(client, "edit_chat_title", None)
        if callable(helper):
            await helper(chat_id, clean_title)
            return
        entity = await client.get_input_entity(chat_id)
        if isinstance(entity, types.InputPeerChannel):
            await client(functions.channels.EditTitleRequest(channel=entity, title=clean_title))
        else:
            await client(functions.messages.EditChatTitleRequest(chat_id=abs(int(chat_id)), title=clean_title))

    async def sync_bindings(self) -> dict[str, int]:
        """Implement `/sync`: update bound group/topic titles & avatars from latest `/v1/contacts`."""
        contacts = await self.refresh_contacts()
        stats = {"contacts": len(contacts), "titles_updated": 0, "avatars_updated": 0, "errors": 0}

        for wx_thread, tg_chat, old_title, _created in self.store.list_threads():
            contact = self._contacts.get(wx_thread)
            is_group = bool(contact.get("is_group")) if contact else wx_thread.endswith("@chatroom")
            new_title = self.format_chat_title(wx_thread, is_group=is_group, fallback=old_title)
            try:
                if new_title and new_title != old_title:
                    await self._edit_chat_title(tg_chat, new_title)
                    self.store.update_title(wx_thread, new_title)
                    stats["titles_updated"] += 1
                if await self._sync_chat_avatar(tg_chat, wx_thread):
                    stats["avatars_updated"] += 1
            except Exception:
                stats["errors"] += 1
                log.warning("Sync failed for thread %s (chat %s)", wx_thread, tg_chat, exc_info=True)

        for wx_thread, tg_chat, tg_topic, old_title, _created in self.store.list_all_topics():
            contact = self._contacts.get(wx_thread)
            is_group = bool(contact.get("is_group")) if contact else wx_thread.endswith("@chatroom")
            new_title = self.format_chat_title(wx_thread, is_group=is_group, fallback=old_title)
            try:
                if new_title and new_title != old_title:
                    await self._edit_chat_title(tg_chat, new_title, topic_id=tg_topic)
                    self.store.update_topic_title(wx_thread, new_title)
                    stats["titles_updated"] += 1
                if tg_topic == 0 and await self._sync_chat_avatar(tg_chat, wx_thread):
                    stats["avatars_updated"] += 1
            except Exception:
                stats["errors"] += 1
                log.warning("Sync failed for topic %s (%s:%s)", wx_thread, tg_chat, tg_topic, exc_info=True)

        return stats

    # --- self-sent deduplication race guard -------------------------------
    def _begin_inflight_send(self, thread_id: str) -> asyncio.Event:
        ev = asyncio.Event()
        self._inflight_sends.setdefault(thread_id, []).append(ev)
        return ev

    def _end_inflight_send(self, thread_id: str, ev: asyncio.Event) -> None:
        ev.set()
        lst = self._inflight_sends.get(thread_id)
        if lst:
            with contextlib.suppress(ValueError):
                lst.remove(ev)
            if not lst:
                self._inflight_sends.pop(thread_id, None)

    async def _wait_inflight_sends(self, thread_id: str, *, timeout: float = 5.0) -> None:
        events = list(self._inflight_sends.get(thread_id) or ())
        if not events:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in events)), timeout=timeout)

    # --- SSE event dispatch -----------------------------------------------
    async def handle_event(self, event: dict[str, Any], *, from_outbox: bool = False) -> None:
        ev_type = str(event.get("type") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}

        try:
            if ev_type == "message.created":
                await self._handle_message_created(data, from_outbox=from_outbox)
            elif ev_type == "message.revoked":
                await self._handle_message_revoked(data)
            elif ev_type == "contact.updated":
                wxid = str(data.get("wxid") or "").strip()
                if wxid:
                    self._contacts[wxid] = data
            elif ev_type == "session.read":
                await self._handle_session_read(data)
            elif ev_type == "friend_request.created":
                await self._handle_friend_request_created(data)
            elif ev_type == "auth.changed":
                if data.get("wxid"):
                    self.moments.self_wxid = str(data["wxid"]).strip()
                if data.get("nickname"):
                    self.moments.self_nickname = str(data["nickname"]).strip()
                await self.wx_login.on_auth_changed(data)
            elif ev_type == "call.offered":
                ev_ts = int(event.get("timestamp") or 0)
                await self.calls.on_call_offered(data, event_timestamp=ev_ts)
            elif ev_type == "call.updated":
                await self.calls.on_call_updated(data)
            elif ev_type == "call.ended":
                await self.calls.on_call_ended(data)
            elif ev_type == "moment_notice.committed":
                await self.moments.on_moment_notice_committed(data)
            elif ev_type == "moment_notice.read":
                await self.moments.on_moment_notice_read(data)
            elif ev_type == "moment_feed.updated":
                await self.moments.on_moment_feed_updated(data)
            elif ev_type == "moment_feed.read":
                await self.moments.on_moment_feed_read(data)
            elif ev_type == "moment.published":
                await self.moments.on_moment_published(data)
        except _TRANSIENT_ERRORS as exc:
            if from_outbox:
                raise
            thread_id = str(data.get("thread_id") or data.get("momentId") or ev_type or "default")
            msg_uid = str(data.get("msg_uid") or data.get("svr_id") or data.get("id") or "")
            dedupe = f"{ev_type}:{thread_id}:{msg_uid}" if msg_uid else ""
            delay = float(getattr(exc, "seconds", 5.0)) if isinstance(exc, FloodWaitError) else 5.0
            self.store.enqueue_outbox(
                session_key=thread_id,
                kind=ev_type,
                payload=event,
                dedupe_key=dedupe,
                next_retry_at=time.time() + max(1.0, delay),
                last_error=str(exc),
                max_items=self.config.outbox_max_items,
            )
            log.warning("Transient Telegram error on %s; enqueued into tg_outbox: %s", ev_type, exc)

    async def _handle_message_created(self, data: dict[str, Any], *, from_outbox: bool = False) -> None:
        thread_id = str(data.get("thread_id") or "").strip()
        if not thread_id or self.is_skipped_thread(thread_id):
            return
        msg_uid = str(data.get("msg_uid") or "").strip()
        svr_id = str(data.get("svr_id") or "").strip()
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        is_oa = self.is_official_account_thread(thread_id, data)
        sender_name = str(data.get("sender_name") or "").strip()
        msg_type = str(data.get("msg_type") or "unknown").lower()
        if msg_type in ("ignored", "message.ignored"):
            return

        # Self-sent deduplication (including concurrent SSE-before-HTTP-return race guard!)
        if is_sender:
            await self._wait_inflight_sends(thread_id)
            if svr_id and self.store.claim_echo(thread_id, svr_id, msg_uid):
                log.debug("Suppressed TG-originated echo thread=%s svr_id=%s", thread_id, svr_id)
                return

        # Skip already-delivered messages on cursor replay
        if msg_uid and self.store.seen_wx_msg(msg_uid):
            return

        # Suppress duplicate plain-text local 10000 recall/pat notice right after a TG-initiated action
        if msg_type == "system" and self._recent_tg_recall_threads.get(thread_id, 0.0) > time.monotonic():
            sys_txt = str(data.get("text") or "").lower()
            if any(k in sys_txt for k in ("你撤回了一条消息", "you recalled a message")):
                self._recent_tg_recall_threads.pop(thread_id, None)
                return
        if msg_type == "pat" and self._recent_tg_pats.get(thread_id, 0.0) > time.monotonic():
            self._recent_tg_pats.pop(thread_id, None)
            return

        # Preserve strict per-thread FIFO if this thread already has pending outbox rows
        if not from_outbox and self.store.outbox_has_session(thread_id):
            dedupe = f"message.created:{thread_id}:{msg_uid or svr_id}" if (msg_uid or svr_id) else ""
            self.store.enqueue_outbox(
                session_key=thread_id,
                kind="message.created",
                payload={"type": "message.created", "data": data},
                dedupe_key=dedupe,
                next_retry_at=time.time(),
                max_items=self.config.outbox_max_items,
            )
            return

        fallback_name = sender_name if not is_group else thread_id
        tg_chat, tg_topic = await self.resolve_target(
            thread_id,
            is_group=is_group,
            is_official_account=is_oa,
            fallback_name=fallback_name,
        )

        # Resolve Telegram reply_to if quoting a mapped message
        quote = data.get("quote") if isinstance(data.get("quote"), dict) else None
        reply_to: int | None = tg_topic if tg_topic > 0 else None
        quote_mapped = False
        if quote and quote.get("svr_id"):
            hit = self.store.tg_for_wx(thread_id, None, str(quote["svr_id"]), side="bot", tg_chat=tg_chat)
            if hit:
                reply_to = hit[1]
                quote_mapped = True

        # Album aggregation for rapid consecutive images/videos without quotes
        if (
            not from_outbox
            and self.config.album_window_sec > 0
            and msg_type in ("image", "video")
            and not quote
            and (data.get("media") or {}).get("available", True)
        ):
            await self._enqueue_album_item(thread_id, tg_chat, tg_topic, data)
            return

        # Flush any pending album for this thread before sending a non-album message to keep ordering
        if thread_id in self._album_buffers:
            await self.flush_album(thread_id)

        try:
            await self._deliver_single_message(
                data=data,
                thread_id=thread_id,
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                reply_to=reply_to,
                quote_mapped=quote_mapped,
            )
        except Exception as exc:
            if tg_topic > 0 and _is_topic_deleted_error(exc):
                log.info("Forum topic %s:%s deleted; recreating topic for %s", tg_chat, tg_topic, thread_id)
                tg_chat, tg_topic = await self._recreate_deleted_topic(
                    thread_id,
                    is_group=is_group,
                    is_official_account=is_oa,
                    fallback_name=fallback_name,
                )
                new_reply_to = tg_topic if (tg_topic > 0 and not quote_mapped) else reply_to
                await self._deliver_single_message(
                    data=data,
                    thread_id=thread_id,
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    reply_to=new_reply_to,
                    quote_mapped=quote_mapped,
                )
            else:
                raise

        # Mark mobile/WeChat-originated self-sent messages in `sent` after delivery so `/recall`
        # and Telegram single-message delete auto-revoke work on phone-sent messages too!
        if is_sender and svr_id:
            self.store.add_sent(thread_id, svr_id)

    def _record_tg_msg(
        self,
        sent_msg: Any,
        *,
        tg_chat: int,
        thread_id: str,
        msg_uid: str | None,
        svr_id: str | None,
        sender_name: str = "",
        snippet_text: str = "",
    ) -> None:
        tg_msg_id = getattr(sent_msg, "id", None)
        if tg_msg_id is None:
            return
        mid = int(tg_msg_id)
        self.store.map_message(tg_chat, "bot", mid, thread_id, msg_uid, svr_id)
        if int(tg_chat) < -1000000000000:
            self.store.map_message(tg_chat, "user", mid, thread_id, msg_uid, svr_id)
        if snippet_text or sender_name:
            self._msg_snippets[(tg_chat, mid)] = (sender_name, snippet_text)
            if len(self._msg_snippets) > 5000:
                self._msg_snippets.pop(next(iter(self._msg_snippets)))

        tg_date = extract_tg_msg_date(sent_msg)
        media_uid = extract_tg_media_uid(sent_msg)
        raw_plain = getattr(sent_msg, "message", None)
        text_hash = self.store.normalize_fwd_text_hash(raw_plain) if isinstance(raw_plain, str) else ""
        if tg_date > 0 and (media_uid or text_hash):
            self.store.index_tg_forward(
                tg_chat,
                "bot",
                mid,
                tg_date=tg_date,
                sender_kind="bot",
                media_uid=media_uid,
                text_hash=text_hash,
                wx_thread=thread_id,
                wx_msg=msg_uid,
                wx_server=svr_id,
            )

    async def _get_bot_username(self) -> str:
        with contextlib.suppress(Exception):
            me = await self._ensure_bot_identity()
            return str(getattr(me, "username", "") or "")
        return ""

    @staticmethod
    def _build_card_caption(
        *,
        sender_name: str = "",
        is_group: bool = False,
        is_sender: bool = False,
        mentioned_me: bool = False,
        quote: dict[str, Any] | None = None,
        quote_mapped: bool = False,
        extra_text: str = "",
        extra_html: str = "",
    ) -> str | None:
        parts: list[str] = []
        hdr = format_sender_header(
            sender_name,
            is_group=is_group,
            is_sender=is_sender,
            mentioned_me=mentioned_me,
        ).rstrip("\n")
        if hdr:
            parts.append(hdr)
        if quote and not quote_mapped:
            parts.append(format_quote_blockquote(quote).rstrip("\n"))
        clean_note = (extra_text or "").strip()
        if clean_note:
            parts.append(escape_html(convert_wechat_emojis(clean_note)))
        clean_html = (extra_html or "").strip()
        if clean_html:
            parts.append(clean_html)
        joined = "\n".join(p for p in parts if p).strip()
        return joined or None

    @staticmethod
    def _pick_link_title(link_title: str, cached_title: str) -> str:
        lt = (link_title or "").strip()
        ct = (cached_title or "").strip()
        if (
            ct
            and ct not in _GENERIC_LINK_TITLES
            and (not lt or lt in _GENERIC_LINK_TITLES or lt.endswith("的小红书笔记"))
        ):
            return ct
        return lt or ct

    async def _deliver_link(
        self,
        *,
        link: dict[str, Any],
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        send_kw: dict[str, Any],
        quote: dict[str, Any] | None = None,
        quote_mapped: bool = False,
        mentioned_me: bool = False,
        user_note: str = "",
    ) -> None:
        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        sender_name = str(data.get("sender_name") or "")

        raw_url = str(link.get("url") or "").strip()
        url = clean_tracking_url(raw_url) or raw_url
        cached = self.store.get_cached_article(url) if url else None
        if cached is None and raw_url and raw_url != url:
            cached = self.store.get_cached_article(raw_url)

        allow_social_fetch = bool(
            self.config.render_image_cards
            or self.config.enrich_links
            or self.reader.enabled
            or self.link_http_client is not None
        )
        is_social = bool(url and (is_xhs_note_url(url) or is_douyin_video_url(url) or is_bili_video_url(url)))
        if cached is None and is_social and allow_social_fetch:
            cached = await self.social.enrich_link(url)
        elif cached is None and self.config.enrich_links and url:
            cached = await enrich_link_metadata(url, self.store, self.link_http_client)

        effective_url = str((cached or {}).get("url") or url).strip()
        merged_title = self._pick_link_title(
            str(link.get("title") or ""),
            str((cached or {}).get("title") or ""),
        )
        merged_desc = str(link.get("description") or (cached or {}).get("description") or "").strip()
        source_name = str(
            link.get("source_name")
            or (cached or {}).get("account")
            or link.get("app_name")
            or ""
        ).strip()
        raw_app_type = link.get("app_type")
        app_type = int(raw_app_type) if str(raw_app_type or "").isdigit() else None

        effective_link: dict[str, Any] = {
            **link,
            "url": effective_url,
            "title": merged_title or effective_url or "分享链接",
            "description": merged_desc,
            "source_name": source_name,
        }
        src_info = identify_link_source(effective_link, app_type)
        rendered, btn_label, btn_url = format_link_card(
            effective_link,
            sender_name=sender_name,
            is_group=is_group,
            is_sender=is_sender,
            mentioned_me=mentioned_me,
            cached_article=cached,
        )
        if user_note.strip():
            rendered = f"{rendered}\n💬 {escape_html(convert_wechat_emojis(user_note.strip()))}"

        bot_uname = await self._get_bot_username() if self.reader.enabled else ""
        wrap_url = (
            (lambda u: self.reader.build_article_url(u, bot_username=bot_uname))
            if self.reader.enabled
            else None
        )
        extra_blocks = [
            blk
            for blk in (
                format_oa_secondary_articles(link.get("articles"), wrap_url=wrap_url),
                format_mini_program_meta(link.get("mini_program")),
            )
            if blk
        ]
        extra_html = "\n".join(extra_blocks)
        if extra_html:
            rendered = f"{rendered}\n{extra_html}"

        if effective_url:
            if self.reader.enabled:
                reader_url = self.reader.build_article_url(effective_url, bot_username=bot_uname)
                if reader_url:
                    send_kw["buttons"] = [
                        [
                            Button.url(src_info.button_label, reader_url),
                            Button.url("🔗 原链接", effective_url),
                        ]
                    ]
                else:
                    send_kw["buttons"] = [[Button.url(src_info.button_label, effective_url)]]
            elif btn_label and btn_url:
                send_kw["buttons"] = [[Button.url(btn_label, btn_url)]]

        cover_url = str(
            link.get("thumb_url")
            or link.get("cover")
            or (cached or {}).get("cover")
            or ""
        ).strip()
        is_wx_oa_url = "mp.weixin.qq.com" in (urlparse(effective_url).netloc or "").lower()
        cover_client = self.link_http_client or (self.social._ensure_http() if self.config.article_proxy else None)

        sent = None
        cover_hit: tuple[bytes, str] | None = None
        # 1. WeChat Official Account article with oa_cover_photo=True -> keep full-bleed cover photo + caption
        if is_wx_oa_url and self.config.oa_cover_photo and cover_url:
            cover_hit = await fetch_link_cover_photo(cover_url, http_client=cover_client)
            if cover_hit is not None:
                cover_bytes, cover_name = cover_hit
                buf = io.BytesIO(cover_bytes)
                buf.name = cover_name
                sent = await self.bot.send_file(tg_chat, buf, caption=rendered, **send_kw)

        # 2. WeChat-style horizontal Pillow PNG link card (with rounded thumbnail & vector brand badge)
        if sent is None and self.config.render_image_cards:
            if cover_hit is None and cover_url:
                cover_hit = await fetch_link_cover_photo(cover_url, http_client=cover_client)
            thumb_bytes = cover_hit[0] if cover_hit is not None else None
            card_png = await asyncio.to_thread(
                render_link_card,
                title=convert_wechat_emojis(effective_link["title"]),
                description=convert_wechat_emojis(merged_desc),
                url=effective_url,
                source_name=source_name or None,
                app_type=app_type,
                thumbnail_bytes=thumb_bytes,
            )
            if card_png is not None:
                card_caption = self._build_card_caption(
                    sender_name=sender_name,
                    is_group=is_group,
                    is_sender=is_sender,
                    mentioned_me=mentioned_me,
                    quote=quote,
                    quote_mapped=quote_mapped,
                    extra_text=user_note,
                    extra_html=extra_html,
                )
                buf = io.BytesIO(card_png)
                buf.name = "link_card.png"
                sent = await self.bot.send_file(tg_chat, buf, caption=card_caption, **send_kw)

        # 3. Non-card cover photo mode (when render_image_cards=False and oa_cover_photo=True)
        if sent is None and not is_wx_oa_url and self.config.oa_cover_photo and cover_url:
            if cover_hit is None:
                cover_hit = await fetch_link_cover_photo(cover_url, http_client=cover_client)
            if cover_hit is not None:
                cover_bytes, cover_name = cover_hit
                buf = io.BytesIO(cover_bytes)
                buf.name = cover_name
                sent = await self.bot.send_file(tg_chat, buf, caption=rendered, **send_kw)

        if sent is None:
            sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
        self._record_tg_msg(
            sent,
            tg_chat=tg_chat,
            thread_id=thread_id,
            msg_uid=msg_uid,
            svr_id=svr_id,
            sender_name=sender_name,
            snippet_text=str(effective_link.get("title") or effective_url),
        )

    async def _deliver_single_message(
        self,
        *,
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        tg_topic: int,
        reply_to: int | None,
        quote_mapped: bool,
    ) -> None:
        _ = tg_topic
        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        mentioned_me = self._is_mentioned_me(data)
        sender_name = str(data.get("sender_name") or "")
        msg_type = str(data.get("msg_type") or "unknown").lower()
        text = str(data.get("text") or "")
        quote = data.get("quote") if isinstance(data.get("quote"), dict) else None
        media = data.get("media") if isinstance(data.get("media"), dict) else None

        send_kw: dict[str, Any] = {"parse_mode": "html"}
        if reply_to:
            send_kw["reply_to"] = reply_to
        # Mute mobile self-sent sync messages AND WeChat muted sessions (unless @me / @all)
        is_muted_thread = self.config.sync_wechat_mute and self._is_thread_muted(thread_id, data)
        if (is_sender or is_muted_thread) and not mentioned_me:
            send_kw["silent"] = True

        if msg_type == "text":
            extracted_link = extract_text_link(text)
            if extracted_link is not None:
                await self._deliver_link(
                    link=extracted_link,
                    data=data,
                    thread_id=thread_id,
                    tg_chat=tg_chat,
                    send_kw=send_kw,
                    quote=quote,
                    quote_mapped=quote_mapped,
                    mentioned_me=mentioned_me,
                    user_note=str(extracted_link.get("note") or ""),
                )
                return

            rendered = format_text_message(
                text,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                mentioned_me=mentioned_me,
                quote=quote,
                quote_mapped=quote_mapped,
            )
            sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=text,
            )
            return

        if msg_type == "image":
            await self._deliver_media_item(
                data=data, thread_id=thread_id, tg_chat=tg_chat, send_kw=send_kw,
                fallback_label="[图片]", quote_mapped=quote_mapped, mentioned_me=mentioned_me,
            )
            return

        if msg_type == "voice":
            await self._deliver_voice(
                data=data, thread_id=thread_id, tg_chat=tg_chat, send_kw=send_kw, mentioned_me=mentioned_me,
            )
            return

        if msg_type in ("video", "file"):
            await self._deliver_media_item(
                data=data, thread_id=thread_id, tg_chat=tg_chat, send_kw=send_kw,
                fallback_label="[视频]" if msg_type == "video" else "[文件]",
                force_document=(msg_type == "file"),
                quote_mapped=quote_mapped,
                mentioned_me=mentioned_me,
            )
            return

        if msg_type == "sticker":
            await self._deliver_sticker(
                data=data, thread_id=thread_id, tg_chat=tg_chat, send_kw=send_kw, mentioned_me=mentioned_me,
            )
            return

        if msg_type == "link":
            link = data.get("link") if isinstance(data.get("link"), dict) else {"url": text, "title": text}
            await self._deliver_link(
                link=link,
                data=data,
                thread_id=thread_id,
                tg_chat=tg_chat,
                send_kw=send_kw,
                quote=quote,
                quote_mapped=quote_mapped,
                mentioned_me=mentioned_me,
            )
            return

        if msg_type == "chat_history":
            ch = data.get("chat_history") if isinstance(data.get("chat_history"), dict) else {
                "title": "聊天记录", "desc": text, "items": [],
            }
            hist_key = msg_uid or (f"{thread_id}:{svr_id}" if svr_id else "")
            hid = (
                self.store.history_id(
                    hist_key,
                    thread_id,
                    svr_id,
                    source_json=json.dumps(ch, ensure_ascii=False),
                )
                if hist_key
                else ""
            )
            if self.reader.enabled and hid:
                bot_uname = await self._get_bot_username()
                hist_url = self.reader.build_history_url(hid, bot_username=bot_uname)
                if hist_url:
                    send_kw["buttons"] = [[Button.url("📜 查看聊天记录", hist_url)]]

            sent = None
            if self.config.render_image_cards:
                items = ch.get("items") if isinstance(ch.get("items"), list) else []
                preview_lines: list[str] = []
                if items:
                    for it in items[:6]:
                        if isinstance(it, dict):
                            who = str(it.get("sender") or "").strip()
                            body = convert_wechat_emojis(str(it.get("content") or "").strip())
                            line = f"{who}: {body}" if (who and body) else (body or who)
                            if line:
                                preview_lines.append(line)
                else:
                    for ln in str(ch.get("desc") or "").splitlines():
                        clean_ln = convert_wechat_emojis(ln.strip())
                        if clean_ln:
                            preview_lines.append(clean_ln)

                card_png = await asyncio.to_thread(
                    render_chat_history_card,
                    title=convert_wechat_emojis(str(ch.get("title") or "聊天记录")),
                    preview_lines=preview_lines[:6],
                    item_count=len(items),
                )
                if card_png is not None:
                    card_caption = self._build_card_caption(
                        sender_name=sender_name,
                        is_group=is_group,
                        is_sender=is_sender,
                        mentioned_me=mentioned_me,
                        quote=quote,
                        quote_mapped=quote_mapped,
                    )
                    img_buf = io.BytesIO(card_png)
                    img_buf.name = "chat_history_card.png"
                    sent = await self.bot.send_file(tg_chat, img_buf, caption=card_caption, **send_kw)
                    if not self.reader.enabled:
                        html_bytes = render_chat_history_html(ch)
                        doc_buf = io.BytesIO(html_bytes)
                        doc_buf.name = chat_history_filename(ch)
                        doc_kw: dict[str, Any] = {"silent": True, "force_document": True}
                        reply_id = getattr(sent, "id", None) or reply_to
                        if reply_id:
                            doc_kw["reply_to"] = reply_id
                        await self.bot.send_file(tg_chat, doc_buf, **doc_kw)

            if sent is None:
                summary = format_chat_history_summary(
                    ch,
                    sender_name=sender_name,
                    is_group=is_group,
                    is_sender=is_sender,
                    mentioned_me=mentioned_me,
                )
                html_bytes = render_chat_history_html(ch)
                fname = chat_history_filename(ch)
                buf = io.BytesIO(html_bytes)
                buf.name = fname
                sent = await self.bot.send_file(tg_chat, buf, caption=summary, force_document=True, **send_kw)

            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=str(ch.get("title") or "[聊天记录]"),
            )
            return

        if msg_type == "card":
            card = data.get("card") if isinstance(data.get("card"), dict) else {}
            sent = None
            if self.config.render_image_cards:
                card_wxid = str(card.get("wxid") or card.get("username") or "").strip()
                is_oa_card = bool(card.get("is_official")) or card_wxid.startswith("gh_")
                avatar_bytes = await self._fetch_contact_avatar_bytes(
                    card_wxid,
                    fallback_url=str(card.get("avatar_url") or ""),
                )
                card_png = await asyncio.to_thread(
                    render_contact_card,
                    nickname=convert_wechat_emojis(str(card.get("nickname") or "")),
                    wxid=card_wxid or None,
                    alias=str(card.get("alias") or "") or None,
                    is_official=is_oa_card,
                    signature=convert_wechat_emojis(str(card.get("signature") or card.get("desc") or "")) or None,
                    region=str(card.get("region") or "") or None,
                    avatar_bytes=avatar_bytes,
                )
                if card_png is not None:
                    card_caption = self._build_card_caption(
                        sender_name=sender_name,
                        is_group=is_group,
                        is_sender=is_sender,
                        mentioned_me=mentioned_me,
                        quote=quote,
                        quote_mapped=quote_mapped,
                    )
                    buf = io.BytesIO(card_png)
                    buf.name = "contact_card.png"
                    sent = await self.bot.send_file(tg_chat, buf, caption=card_caption, **send_kw)

            if sent is None:
                rendered = format_contact_card(
                    card,
                    sender_name=sender_name,
                    is_group=is_group,
                    is_sender=is_sender,
                    mentioned_me=mentioned_me,
                )
                sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=str(card.get("nickname") or "[名片]"),
            )
            return

        if msg_type == "location":
            loc = data.get("location") if isinstance(data.get("location"), dict) else {}
            lat, lng = loc.get("lat"), loc.get("lng")
            rendered = format_location(
                loc,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                mentioned_me=mentioned_me,
            )
            if lat is not None and lng is not None:
                if is_sender:
                    sender_prefix = "📱 我: "
                elif mentioned_me:
                    sender_prefix = f"🔔@我 · {sender_name or '群成员'}: "
                elif is_group and sender_name:
                    sender_prefix = f"{sender_name}: "
                else:
                    sender_prefix = ""

                venue_pair = build_location_venue(loc, sender_prefix=sender_prefix)
                if venue_pair is not None:
                    v_title, v_addr = venue_pair
                    venue = types.InputMediaVenue(
                        geo_point=types.InputGeoPoint(lat=float(lat), long=float(lng)),
                        title=v_title,
                        address=v_addr,
                        provider="",
                        venue_id="",
                        venue_type="",
                    )
                    venue_kw = {k: v for k, v in send_kw.items() if k != "parse_mode"}
                    sent = await self.bot.send_file(tg_chat, venue, **venue_kw)
                else:
                    geo = types.InputMediaGeoPoint(types.InputGeoPoint(lat=float(lat), long=float(lng)))
                    sent = await self.bot.send_file(tg_chat, geo, caption=rendered, **send_kw)
            else:
                sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=str(loc.get("poi_name") or loc.get("label") or "[位置]"),
            )
            return

        if msg_type == "pat":
            sent = await self.bot.send_message(tg_chat, format_pat(text), **send_kw)
            self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)
            return

        if msg_type == "transfer":
            payment = data.get("payment") if isinstance(data.get("payment"), dict) else {}
            rendered = format_transfer(
                text,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                payment=payment,
            )
            claimable = (
                bool(payment.get("claimable"))
                if "claimable" in payment
                else bool(not is_group and not is_sender)
            )
            hints = [
                str(x)
                for x in (payment.get("feedesc"), payment.get("memo"), payment.get("title"), text)
                if str(x or "").strip()
            ]
            amount_text = str(payment.get("feedesc") or payment.get("amount") or "").strip()
            raw_memo = convert_wechat_emojis(str(payment.get("memo") or payment.get("pay_memo") or text or "").strip())
            memo_text = "" if raw_memo in ("[转账]", "[微信转账]", amount_text) else raw_memo
            pay_status = str(payment.get("status") or "pending").strip()

            sent = None
            if self.config.render_image_cards:
                card_png = await asyncio.to_thread(
                    render_transfer_card,
                    amount_text=amount_text or None,
                    status=pay_status,
                    outgoing=is_sender,
                    memo=memo_text or None,
                )
                if card_png is not None:
                    hdr_caption = self._build_card_caption(
                        sender_name=sender_name,
                        is_group=is_group,
                        is_sender=is_sender,
                        mentioned_me=mentioned_me,
                        quote=quote,
                        quote_mapped=quote_mapped,
                    )
                    if claimable:
                        tok = self._register_pay_claim_token(
                            thread_id=thread_id,
                            kind="transfer",
                            svr_id=svr_id,
                            msg_uid=msg_uid,
                            hint_texts=hints,
                            base_html=rendered,
                            card_meta={
                                "is_image_card": True,
                                "amount_text": amount_text,
                                "memo": memo_text,
                                "outgoing": is_sender,
                                "header_html": hdr_caption or "",
                            },
                        )
                        send_kw["buttons"] = [[Button.inline("💸 确认收款", f"{PAY_CALLBACK_PREFIX}{tok}")]]
                    buf = io.BytesIO(card_png)
                    buf.name = "transfer_card.png"
                    sent = await self.bot.send_file(tg_chat, buf, caption=hdr_caption, **send_kw)

            if sent is None:
                if claimable:
                    tok = self._register_pay_claim_token(
                        thread_id=thread_id,
                        kind="transfer",
                        svr_id=svr_id,
                        msg_uid=msg_uid,
                        hint_texts=hints,
                        base_html=rendered,
                    )
                    send_kw["buttons"] = [[Button.inline("💸 确认收款", f"{PAY_CALLBACK_PREFIX}{tok}")]]
                sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)
            return

        if msg_type == "red_packet":
            payment = data.get("payment") if isinstance(data.get("payment"), dict) else {}
            rendered = format_red_packet(
                text,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                payment=payment,
            )
            claimable = (
                bool(payment.get("claimable"))
                if "claimable" in payment
                else bool(not is_group and not is_sender)
            )
            hints = [str(x) for x in (payment.get("title"), text) if str(x or "").strip()]
            raw_rp_title = convert_wechat_emojis(str(payment.get("title") or payment.get("wishing") or text or "").strip())
            rp_title = "" if raw_rp_title in ("[红包]", "[微信红包]") else raw_rp_title
            rp_status = str(payment.get("status") or "unopened").strip()

            sent = None
            if self.config.render_image_cards:
                card_png = await asyncio.to_thread(
                    render_red_packet_card,
                    title=rp_title or None,
                    status=rp_status,
                    is_group=is_group,
                )
                if card_png is not None:
                    hdr_caption = self._build_card_caption(
                        sender_name=sender_name,
                        is_group=is_group,
                        is_sender=is_sender,
                        mentioned_me=mentioned_me,
                        quote=quote,
                        quote_mapped=quote_mapped,
                    )
                    if claimable:
                        tok = self._register_pay_claim_token(
                            thread_id=thread_id,
                            kind="red_packet",
                            svr_id=svr_id,
                            msg_uid=msg_uid,
                            hint_texts=hints,
                            base_html=rendered,
                            card_meta={
                                "is_image_card": True,
                                "title": rp_title,
                                "is_group": is_group,
                                "header_html": hdr_caption or "",
                            },
                        )
                        send_kw["buttons"] = [[Button.inline("🧧 拆开红包", f"{PAY_CALLBACK_PREFIX}{tok}")]]
                    buf = io.BytesIO(card_png)
                    buf.name = "red_packet_card.png"
                    sent = await self.bot.send_file(tg_chat, buf, caption=hdr_caption, **send_kw)

            if sent is None:
                if claimable:
                    tok = self._register_pay_claim_token(
                        thread_id=thread_id,
                        kind="red_packet",
                        svr_id=svr_id,
                        msg_uid=msg_uid,
                        hint_texts=hints,
                        base_html=rendered,
                    )
                    send_kw["buttons"] = [[Button.inline("🧧 拆开红包", f"{PAY_CALLBACK_PREFIX}{tok}")]]
                sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)
            return

        if msg_type == "call":
            call_info = data.get("call") if isinstance(data.get("call"), dict) else {"text": text}
            rendered = format_call_record(
                call_info,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                mentioned_me=mentioned_me,
            )
            sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=str(call_info.get("text") or "[通话]"),
            )
            return

        if msg_type in ("channels", "channels_live"):
            ch_info = data.get("channels") if isinstance(data.get("channels"), dict) else {"title": text}
            is_live = msg_type == "channels_live"
            rendered = format_channels_card(
                ch_info,
                is_live=is_live,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                mentioned_me=mentioned_me,
            )
            sent: Any = None
            media_items = ch_info.get("media_items") if isinstance(ch_info.get("media_items"), list) else []
            if not is_live and self.config.channels_video_inline and msg_uid and media_items:
                max_bytes = max(1, int(self.config.channels_max_inline_mb)) * 1024 * 1024
                vid_item = next(
                    (it for it in media_items if isinstance(it, dict) and it.get("kind") == "video"),
                    None,
                )
                if vid_item is not None:
                    v_size = int(vid_item.get("size") or 0)
                    if v_size <= 0 or v_size <= max_bytes:
                        with contextlib.suppress(WeChatdError, Exception):
                            v_idx = int(vid_item.get("index", 0))
                            v_raw, _v_mime = await self.wechat.channels_media(msg_uid, v_idx, tier="full")
                            if v_raw and len(v_raw) <= max_bytes:
                                if len(v_raw) > 10 * 1024 * 1024:
                                    v_file = await upload_file_fast(self.bot, v_raw, file_name="channels.mp4")
                                else:
                                    v_file = io.BytesIO(v_raw)
                                    v_file.name = "channels.mp4"
                                dur_s = int(round(float(vid_item.get("duration_sec") or ch_info.get("duration_sec") or 0)))
                                vw = int(vid_item.get("width") or 0)
                                vh = int(vid_item.get("height") or 0)
                                attrs = [
                                    types.DocumentAttributeVideo(
                                        duration=max(0, dur_s),
                                        w=max(0, vw),
                                        h=max(0, vh),
                                        supports_streaming=True,
                                    )
                                ]
                                sent = await self.bot.send_file(
                                    tg_chat,
                                    v_file,
                                    caption=rendered,
                                    supports_streaming=True,
                                    attributes=attrs,
                                    **send_kw,
                                )
                else:
                    img_items = [it for it in media_items if isinstance(it, dict) and it.get("kind") == "image"][:10]
                    img_bufs: list[io.BytesIO] = []
                    for pos, it in enumerate(img_items):
                        with contextlib.suppress(WeChatdError, Exception):
                            i_idx = int(it.get("index", pos))
                            i_raw, _i_mime = await self.wechat.channels_media(msg_uid, i_idx, tier="full")
                            if i_raw:
                                bio = io.BytesIO(i_raw)
                                bio.name = f"channels_{pos + 1}.jpg"
                                img_bufs.append(bio)
                    if len(img_bufs) >= 2:
                        sent_list = await self.bot.send_file(tg_chat, img_bufs, caption=rendered, **send_kw)
                        sent = sent_list[0] if isinstance(sent_list, list) and sent_list else sent_list
                    elif len(img_bufs) == 1:
                        sent = await self.bot.send_file(tg_chat, img_bufs[0], caption=rendered, **send_kw)

            thumb_url = str(ch_info.get("thumb_url") or "").strip()
            if sent is None and thumb_url.startswith(("http://", "https://")) and (
                self.config.oa_cover_photo or self.config.render_image_cards
            ):
                cover_client = self.link_http_client or (
                    self.social._ensure_http() if self.config.article_proxy else None
                )
                cover_hit = await fetch_link_cover_photo(thumb_url, http_client=cover_client)
                if cover_hit is not None:
                    cover_bytes, cover_name = cover_hit
                    buf = io.BytesIO(cover_bytes)
                    buf.name = cover_name
                    sent = await self.bot.send_file(tg_chat, buf, caption=rendered, **send_kw)
            if sent is None:
                sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent,
                tg_chat=tg_chat,
                thread_id=thread_id,
                msg_uid=msg_uid,
                svr_id=svr_id,
                sender_name=sender_name,
                snippet_text=str(ch_info.get("title") or ("[视频号直播]" if is_live else "[视频号]")),
            )
            return

        if msg_type == "group_note":
            note = data.get("note") if isinstance(data.get("note"), dict) else {"title": "群接龙", "raw": text}
            rendered = format_group_note(
                note,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                mentioned_me=mentioned_me,
            )
            sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=str(note.get("title") or "[群接龙]"),
            )
            return

        if msg_type == "group_announcement":
            note = data.get("note") if isinstance(data.get("note"), dict) else {"text": text}
            rendered = format_group_announcement(
                note,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                mentioned_me=mentioned_me,
            )
            sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=str(note.get("text") or "[群公告]"),
            )
            return

        if msg_type == "note":
            note = data.get("note") if isinstance(data.get("note"), dict) else {"title": "收藏笔记", "excerpt": text}
            rendered = format_favorite_note(
                note,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                mentioned_me=mentioned_me,
            )
            sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=str(note.get("title") or "[收藏笔记]"),
            )
            return

        if msg_type == "template_notification":
            notif = data.get("note") if isinstance(data.get("note"), dict) else {"title": text or "服务通知"}
            rendered = format_template_notification(
                notif,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
                mentioned_me=mentioned_me,
            )
            notif_url = str(notif.get("url") or "").strip()
            if notif_url.startswith(("http://", "https://")):
                send_kw["buttons"] = [[Button.url("🔗 查看详情", notif_url)]]
            sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=str(notif.get("title") or "[服务通知]"),
            )
            return

        if msg_type == "split_bill":
            payment = data.get("payment") if isinstance(data.get("payment"), dict) else None
            rendered = format_split_bill(
                payment,
                text=text,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
            )
            sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=text or "[群收款]",
            )
            return

        if msg_type == "location_sharing":
            rendered = format_location_sharing(
                text,
                sender_name=sender_name,
                is_group=is_group,
                is_sender=is_sender,
            )
            sent = await self.bot.send_message(tg_chat, rendered, **send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text="[实时位置共享]",
            )
            return

        if msg_type == "system":
            sent = await self.bot.send_message(tg_chat, format_system(text), **send_kw)
            self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)
            return

        # Unknown / fallback
        fallback = format_text_message(
            text or f"[{msg_type}]",
            sender_name=sender_name,
            is_group=is_group,
            is_sender=is_sender,
            mentioned_me=mentioned_me,
            quote=quote,
            quote_mapped=quote_mapped,
        )
        if media and media.get("filename"):
            fallback += f"\n📎 <code>{escape_html(str(media['filename']))}</code>"
        sent = await self.bot.send_message(tg_chat, fallback, **send_kw)
        self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)

    async def _deliver_media_item(
        self,
        *,
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        send_kw: dict[str, Any],
        fallback_label: str,
        force_document: bool = False,
        quote_mapped: bool = False,
        mentioned_me: bool = False,
    ) -> None:
        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        sender_name = str(data.get("sender_name") or "")
        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        quote = data.get("quote") if isinstance(data.get("quote"), dict) else None

        caption_parts: list[str] = []
        hdr = format_sender_header(
            sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me,
        ).rstrip("\n")
        if hdr:
            caption_parts.append(hdr)
        if quote and not quote_mapped:
            caption_parts.append(format_quote_blockquote(quote).rstrip("\n"))
        if data.get("text"):
            caption_parts.append(escape_html(str(data["text"])))

        available = bool(media.get("available", True))
        has_thumb = bool(media.get("has_thumb", False))
        orig_fname = str(media.get("filename") or f"{msg_uid or 'media'}.bin")
        fname = orig_fname
        msg_type = str(data.get("msg_type") or "file").lower()
        base_caption = "\n".join(p for p in caption_parts if p)

        raw: bytes | None = None
        used_thumb_fallback = False
        if msg_uid and available:
            try:
                raw, _mime = await self.wechat.download_media(msg_uid, tier="full")
            except WeChatdError:
                raw = None
        if raw is None and msg_uid and has_thumb:
            try:
                raw, _mime = await self.wechat.download_media(msg_uid, tier="thumb")
                size_bytes = int(media.get("size") or 0)
                size_hint = f" ({size_bytes / (1024 * 1024):.1f} MiB)" if size_bytes > 0 else ""
                caption_parts.append(f"⚠️ 原文件未落盘，已发送缩略图{size_hint}")
                fname = "thumb.jpg"
                force_document = False
                used_thumb_fallback = True
            except WeChatdError:
                raw = None

        fetch_buttons = (
            [[Button.inline("📥 让微信下载并回传", f"{MEDIA_FETCH_CALLBACK_PREFIX}run")]]
            if (msg_uid and (raw is None or used_thumb_fallback))
            else None
        )

        caption = "\n".join(p for p in caption_parts if p)
        if raw is None:
            size_bytes = int(media.get("size") or 0)
            if size_bytes >= 1024 * 1024:
                size_hint = f" ({size_bytes / (1024 * 1024):.1f} MiB)"
            elif size_bytes > 0:
                size_hint = f" ({size_bytes} B)"
            else:
                size_hint = ""
            notice = f"{caption}\n{fallback_label} {escape_html(orig_fname)}{size_hint}（未下载）".strip()
            fb_kw = dict(send_kw)
            if fetch_buttons is not None:
                fb_kw["buttons"] = fetch_buttons
            sent = await self.bot.send_message(tg_chat, notice, **fb_kw)
            self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)
            sent_id = getattr(sent, "id", None)
            if sent_id is not None and fetch_buttons is not None:
                self._remember_unlanded_media(tg_chat, int(sent_id), msg_type=msg_type, filename=orig_fname, base_text=notice)
            return

        if len(raw) > 10 * 1024 * 1024:
            file_arg = await upload_file_fast(self.bot, raw, file_name=fname)
        else:
            file_arg = io.BytesIO(raw)
            file_arg.name = fname

        file_kw = dict(send_kw)
        if fetch_buttons is not None:
            file_kw["buttons"] = fetch_buttons
        sent = await self.bot.send_file(
            tg_chat,
            file_arg,
            caption=caption or None,
            force_document=force_document,
            **file_kw,
        )
        self._record_tg_msg(
            sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
            sender_name=sender_name, snippet_text=fallback_label,
        )
        sent_id = getattr(sent, "id", None)
        if sent_id is not None and fetch_buttons is not None:
            self._remember_unlanded_media(tg_chat, int(sent_id), msg_type=msg_type, filename=orig_fname, base_text=base_caption)

    def _remember_voice_header(self, tg_chat: int, tg_msg_id: int, header_html: str) -> None:
        key = (int(tg_chat), int(tg_msg_id))
        self._voice_headers[key] = header_html
        self._voice_headers.move_to_end(key)
        while len(self._voice_headers) > self._voice_headers_cap:
            self._voice_headers.popitem(last=False)

    async def _recover_voice_header_html(self, tg_chat: int, tg_msg_id: int) -> str:
        get_fn = getattr(self.bot, "get_messages", None)
        if not callable(get_fn):
            return ""
        with contextlib.suppress(Exception):
            res = await get_fn(tg_chat, ids=tg_msg_id)
            msg = res[0] if isinstance(res, list) and res else res
            if msg is None:
                return ""
            raw_msg = str(getattr(msg, "message", "") or "").strip()
            if not raw_msg:
                return ""
            first_line = raw_msg.splitlines()[0].strip()
            if first_line.startswith("📝"):
                return ""
            return f"<b>{escape_html(first_line)}</b>"
        return ""

    async def _send_voice_transcript_replies(
        self,
        tg_chat: int,
        reply_to_msg_id: int,
        transcript_text: str,
    ) -> None:
        for chunk in _chunk_text_utf16(transcript_text, max_units=3800):
            rendered = f"<blockquote>📝 {escape_html(chunk)}</blockquote>"
            await self.bot.send_message(
                tg_chat,
                rendered,
                reply_to=reply_to_msg_id,
                silent=True,
                parse_mode="html",
            )

    async def _deliver_voice(
        self,
        *,
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        send_kw: dict[str, Any],
        mentioned_me: bool = False,
    ) -> None:
        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        sender_name = str(data.get("sender_name") or "")
        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        transcript_info = data.get("transcript") if isinstance(data.get("transcript"), dict) else None
        presaved_text = (
            str(transcript_info.get("text") or "").strip()
            if (transcript_info and transcript_info.get("status") == "done")
            else ""
        )

        header_html = format_sender_header(
            sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me,
        ).rstrip("\n")

        voice_buttons = (
            [[Button.inline("📝 转文字", f"{VOICE_STT_CALLBACK_PREFIX}run")]]
            if (not presaved_text and self.config.voice_stt_button)
            else None
        )

        overflow_text = ""
        if presaved_text:
            bq = f"<blockquote>📝 {escape_html(presaved_text)}</blockquote>"
            combined = f"{header_html}\n{bq}" if header_html else bq
            if _utf16_len_of_html(combined) <= 1024:
                caption: str | None = combined
            else:
                caption = header_html or None
                overflow_text = presaved_text
        else:
            caption = header_html or None

        voice_send_kw = dict(send_kw)
        if voice_buttons is not None:
            voice_send_kw["buttons"] = voice_buttons

        raw: bytes | None = None
        if msg_uid:
            with contextlib.suppress(WeChatdError):
                raw, _ = await self.wechat.download_media(msg_uid, tier="full")
        if not raw:
            dur = media.get("duration_sec") or 0
            base_line = f"{header_html + chr(10) if header_html else ''}🎙️ [语音 {dur}s]（音频未落盘）"
            if presaved_text and not overflow_text:
                base_line = f"{base_line}\n<blockquote>📝 {escape_html(presaved_text)}</blockquote>"
            sent = await self.bot.send_message(tg_chat, base_line, **voice_send_kw)
            self._record_tg_msg(
                sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
                sender_name=sender_name, snippet_text=presaved_text or "[语音]",
            )
            sent_id = getattr(sent, "id", None)
            if sent_id is not None:
                if voice_buttons is not None:
                    self._remember_voice_header(tg_chat, int(sent_id), base_line)
                if overflow_text:
                    await self._send_voice_transcript_replies(tg_chat, int(sent_id), overflow_text)
            return

        try:
            ogg_bytes, duration = await silk_to_opus(raw, pilk_module=self.pilk_module, ffmpeg_bin=self.ffmpeg_bin)
            buf = io.BytesIO(ogg_bytes)
            buf.name = "voice.ogg"
            sent = await self.bot.send_file(
                tg_chat,
                buf,
                caption=caption,
                voice_note=True,
                attributes=[types.DocumentAttributeAudio(duration=int(round(duration or 1)), voice=True)],
                **voice_send_kw,
            )
            remembered_hdr = header_html
        except MediaConversionError as exc:
            log.warning("SILK->Opus conversion failed (%s); falling back to raw attachment", exc)
            buf = io.BytesIO(raw)
            buf.name = str(media.get("filename") or "voice.silk")
            fb_hdr = f"{header_html + chr(10) if header_html else ''}🎙️ [语音原始文件]"
            fb_cap = (
                f"{fb_hdr}\n<blockquote>📝 {escape_html(presaved_text)}</blockquote>"
                if (presaved_text and not overflow_text)
                else fb_hdr
            )
            sent = await self.bot.send_file(tg_chat, buf, caption=fb_cap, force_document=True, **voice_send_kw)
            remembered_hdr = fb_hdr

        self._record_tg_msg(
            sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
            sender_name=sender_name, snippet_text=presaved_text or "[语音]",
        )
        sent_id = getattr(sent, "id", None)
        if sent_id is not None:
            if voice_buttons is not None:
                self._remember_voice_header(tg_chat, int(sent_id), remembered_hdr)
            if overflow_text:
                await self._send_voice_transcript_replies(tg_chat, int(sent_id), overflow_text)

    async def _download_sticker_cdn(
        self,
        cdn_url: str,
        *,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> bytes | None:
        url = (cdn_url or "").strip()
        if not url.startswith(("http://", "https://")):
            return None
        close_client = self.link_http_client is None
        client = self.link_http_client or httpx.AsyncClient(follow_redirects=True, timeout=8.0)
        try:
            resp = await client.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; WeChatLinuxBridge/0.2)"},
                follow_redirects=True,
            )
            if resp.status_code >= 400:
                return None
            body = resp.content
            if not body or len(body) > max_bytes:
                return None
            return body
        except Exception:
            return None
        finally:
            if close_client:
                await client.aclose()

    async def _deliver_sticker(
        self,
        *,
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        send_kw: dict[str, Any],
        mentioned_me: bool = False,
    ) -> None:
        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        sender_name = str(data.get("sender_name") or "")
        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        cdn_url = str(media.get("cdn_url") or "").strip()
        hdr = format_sender_header(
            sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me,
        ).rstrip("\n")

        raw: bytes | None = None
        mime = ""
        tried_cdn = False
        if msg_uid:
            with contextlib.suppress(WeChatdError):
                raw, mime = await self.wechat.download_media(msg_uid, tier="full")
        if not raw and cdn_url:
            tried_cdn = True
            raw = await self._download_sticker_cdn(cdn_url)
            mime = ""
        if not raw:
            text = f"{hdr + chr(10) if hdr else ''}🙂 [表情]"
            sent = await self.bot.send_message(tg_chat, text, **send_kw)
            self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)
            return

        buf: io.BytesIO | None = None
        cached_bytes: bytes = raw
        cached_mime: str = mime

        is_wxgf = raw[:4] == b"wxgf" or "wxgf" in mime.lower()
        if is_wxgf:
            try:
                payload, out_mime = await wxgf_to_sticker(raw, ffmpeg_bin=self.ffmpeg_bin)
                buf = io.BytesIO(payload)
                buf.name = "sticker.webm" if out_mime == "video/webm" else "sticker.webp"
                cached_bytes, cached_mime = payload, out_mime
            except MediaConversionError as exc:
                log.debug("WXGF sticker transcode failed (%s); trying CDN fallback if available", exc)
                if cdn_url and not tried_cdn:
                    cdn_raw = await self._download_sticker_cdn(cdn_url)
                    if cdn_raw:
                        if cdn_raw[:4] == b"wxgf":
                            with contextlib.suppress(MediaConversionError):
                                payload, out_mime = await wxgf_to_sticker(cdn_raw, ffmpeg_bin=self.ffmpeg_bin)
                                buf = io.BytesIO(payload)
                                buf.name = "sticker.webm" if out_mime == "video/webm" else "sticker.webp"
                                cached_bytes, cached_mime = payload, out_mime
                        else:
                            raw = cdn_raw
                            mime = ""
                            is_wxgf = False
                if buf is None and is_wxgf:
                    text = f"{hdr + chr(10) if hdr else ''}🙂 [表情]"
                    sent = await self.bot.send_message(tg_chat, text, **send_kw)
                    self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)
                    return

        if buf is None:
            is_webm = raw[:4] == b"\x1a\x45\xdf\xa3" or "webm" in mime.lower()
            is_gif = raw[:6] in (b"GIF87a", b"GIF89a") or "gif" in mime.lower()
            if is_webm:
                buf = io.BytesIO(raw)
                buf.name = "sticker.webm"
                cached_bytes, cached_mime = raw, "video/webm"
            elif is_gif:
                payload, out_mime = await animated_to_webm_sticker(raw, ffmpeg_bin=self.ffmpeg_bin)
                buf = io.BytesIO(payload)
                buf.name = "sticker.webm" if out_mime == "video/webm" else "sticker.gif"
                cached_bytes, cached_mime = payload, out_mime
            elif (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP") or "webp" in mime.lower():
                buf = io.BytesIO(raw)
                buf.name = "sticker.webp"
                cached_bytes, cached_mime = raw, "image/webp"
            elif raw.startswith(b"\xff\xd8\xff") or "jpeg" in mime.lower():
                buf = io.BytesIO(raw)
                buf.name = "sticker.jpg"
                cached_bytes, cached_mime = raw, "image/jpeg"
            else:
                buf = io.BytesIO(raw)
                buf.name = "sticker.png"
                cached_bytes, cached_mime = raw, mime or "image/png"

        sent = await self.bot.send_file(tg_chat, buf, caption=hdr or None, **send_kw)
        self._record_tg_msg(
            sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id,
            sender_name=sender_name, snippet_text="[表情]",
        )
        sent_id = getattr(sent, "id", None)
        if sent_id is not None:
            self._recent_stickers[(int(tg_chat), int(sent_id))] = (cached_bytes, cached_mime)
            while len(self._recent_stickers) > self._recent_stickers_cap:
                self._recent_stickers.popitem(last=False)

        auto_mode = self.config.sticker_pack_auto
        if (
            not is_sender
            and auto_mode in ("all", "direct")
            and (auto_mode == "all" or not is_group)
            and self.store.owner is not None
        ):
            await self._auto_collect_sticker(cached_bytes, cached_mime)

    async def _auto_collect_sticker(self, raw_bytes: bytes, mime: str) -> None:
        owner = self.store.owner
        if owner is None:
            return
        try:
            bot_me = await self._ensure_bot_identity()
            bot_username = str(getattr(bot_me, "username", "") or "bot")
            await self.sticker_packs.collect_sticker(
                owner_id=int(owner),
                bot_username=bot_username,
                raw_bytes=raw_bytes,
                mime=mime,
                kind="auto",
                title_prefix=self.config.sticker_pack_title_prefix,
                default_emoji=self.config.sticker_pack_emoji,
                is_auto=True,
            )
        except Exception as exc:
            log.debug("Background auto-collect sticker skipped: %s", exc)

    # --- manual /addsticker command ---------------------------------------
    async def handle_addsticker_command(
        self,
        *,
        arg: str = "",
        tg_chat: int,
        cmd_msg_id: int = 0,
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        reply_media_bytes: bytes | None = None,
        reply_media_mime: str = "",
    ) -> dict[str, Any]:
        """Collect a replied WeChat or Telegram sticker/image into a Telegram Sticker Pack."""
        reply_target = cmd_msg_id if cmd_msg_id > 0 else (tg_topic if tg_topic > 0 else None)
        kw_reply: dict[str, Any] = {"parse_mode": "html"}
        if reply_target:
            kw_reply["reply_to"] = reply_target

        owner = self.store.owner
        if owner is None:
            await self.bot.send_message(tg_chat, "⚠️ 尚未绑定主人账号，请先私聊机器人完成登录。", **kw_reply)
            return {"status": "no_owner"}

        effective_reply = (
            int(reply_to_msg_id)
            if (reply_to_msg_id is not None and int(reply_to_msg_id) > 0 and int(reply_to_msg_id) != int(tg_topic))
            else None
        )
        if not effective_reply and reply_media_bytes is None:
            await self.bot.send_message(
                tg_chat,
                "请<b>回复</b>要收藏的表情或图片消息，再发送 <code>/addsticker [包名] [Emoji]</code>。",
                **kw_reply,
            )
            return {"status": "no_reply"}

        try:
            alias, emoji = parse_addsticker_args(arg)
        except ValueError:
            await self.bot.send_message(tg_chat, "⚠️ 该贴纸包名称为系统保留别名，请换一个名称。", **kw_reply)
            return {"status": "reserved_alias"}

        raw_bytes = reply_media_bytes
        mime = reply_media_mime
        if raw_bytes is None and effective_reply is not None:
            cached = self._recent_stickers.get((int(tg_chat), effective_reply))
            if cached is not None:
                raw_bytes, mime = cached
            else:
                entry = self.store.wx_entry_for_tg(tg_chat, effective_reply, side="bot") or self.store.wx_entry_for_tg(
                    tg_chat, effective_reply, side="user"
                )
                if entry and entry[1]:
                    with contextlib.suppress(WeChatdError):
                        raw_bytes, mime = await self.wechat.download_media(str(entry[1]), tier="full")

        if not raw_bytes:
            await self.bot.send_message(tg_chat, "⚠️ 未能读取被回复消息的表情或图片内容。", **kw_reply)
            return {"status": "no_media"}

        try:
            bot_me = await self._ensure_bot_identity()
            bot_username = str(getattr(bot_me, "username", "") or "bot")
            res = await self.sticker_packs.collect_sticker(
                owner_id=int(owner),
                bot_username=bot_username,
                raw_bytes=raw_bytes,
                mime=mime,
                kind="manual",
                alias=alias,
                emoji=emoji,
                title_prefix=self.config.sticker_pack_title_prefix,
                default_emoji=self.config.sticker_pack_emoji,
                is_auto=False,
            )
        except ValueError:
            await self.bot.send_message(tg_chat, "⚠️ 该贴纸包名称为系统保留别名，请换一个名称。", **kw_reply)
            return {"status": "reserved_alias"}
        except (StickerPackError, MediaConversionError) as exc:
            await self.bot.send_message(
                tg_chat,
                f"❌ 收藏贴纸失败：<code>{escape_html(str(exc))}</code>",
                **kw_reply,
            )
            return {"status": "error", "message": str(exc)}

        title = escape_html(str(res.get("title") or "微信表情收藏"))
        url = str(res.get("url") or "")
        count = int(res.get("count") or 1)
        used_emoji = escape_html(str(res.get("emoji") or "😊"))
        if res.get("status") == "duplicate":
            text = f"ℹ️ 这张表情已在贴纸包 <b>{title}</b> 中（共 <code>{count}</code> 张，{used_emoji}）"
        else:
            text = f"✅ 已收藏到贴纸包 <b>{title}</b>（第 <code>{count}</code> 张，{used_emoji}）"
        if url:
            kw_reply["buttons"] = [[Button.url("📦 打开贴纸包", url)]]
        await self.bot.send_message(tg_chat, text, **kw_reply)
        return res

    # --- album aggregation ------------------------------------------------
    async def _enqueue_album_item(self, thread_id: str, tg_chat: int, tg_topic: int, data: dict[str, Any]) -> None:
        buf = self._album_buffers.get(thread_id)
        if buf is None or buf.tg_chat != tg_chat or buf.tg_topic != tg_topic:
            if buf is not None:
                await self.flush_album(thread_id)
            buf = _AlbumBuffer(thread_id=thread_id, tg_chat=tg_chat, tg_topic=tg_topic)
            self._album_buffers[thread_id] = buf

        buf.items.append(data)
        if len(buf.items) >= 10:
            if buf.task and not buf.task.done():
                buf.task.cancel()
            await self.flush_album(thread_id)
            return

        if buf.task and not buf.task.done():
            buf.task.cancel()
        buf.task = asyncio.create_task(self._delayed_flush_album(thread_id))

    async def _delayed_flush_album(self, thread_id: str) -> None:
        try:
            await asyncio.sleep(self.config.album_window_sec)
        except asyncio.CancelledError:
            return
        await self.flush_album(thread_id)

    async def flush_album(self, thread_id: str) -> None:
        buf = self._album_buffers.pop(thread_id, None)
        if buf is None or not buf.items:
            return
        if buf.task and not buf.task.done() and buf.task is not asyncio.current_task():
            buf.task.cancel()

        if len(buf.items) == 1:
            item = buf.items[0]
            reply_to = buf.tg_topic if buf.tg_topic > 0 else None
            await self._deliver_single_message(
                data=item,
                thread_id=thread_id,
                tg_chat=buf.tg_chat,
                tg_topic=buf.tg_topic,
                reply_to=reply_to,
                quote_mapped=False,
            )
            return

        files: list[io.BytesIO] = []
        valid_items: list[dict[str, Any]] = []
        for item in buf.items:
            msg_uid = str(item.get("msg_uid") or "")
            media = item.get("media") if isinstance(item.get("media"), dict) else {}
            try:
                raw, _mime = await self.wechat.download_media(msg_uid, tier="full")
            except WeChatdError:
                continue
            ext = ".mp4" if item.get("msg_type") == "video" else ".jpg"
            bio = io.BytesIO(raw)
            bio.name = str(media.get("filename") or f"{msg_uid}{ext}")
            files.append(bio)
            valid_items.append(item)

        if not files:
            return

        first = valid_items[0]
        is_group = bool(first.get("is_group")) or thread_id.endswith("@chatroom")
        is_sender = bool(first.get("is_sender"))
        caption = format_sender_header(
            str(first.get("sender_name") or ""),
            is_group=is_group,
            is_sender=is_sender,
        ).rstrip("\n") or None

        send_kw: dict[str, Any] = {"parse_mode": "html"}
        if buf.tg_topic > 0:
            send_kw["reply_to"] = buf.tg_topic
        any_mentioned = any(self._is_mentioned_me(it) for it in valid_items)
        is_muted_thread = self.config.sync_wechat_mute and self._is_thread_muted(thread_id, first)
        if (is_sender or is_muted_thread) and not any_mentioned:
            send_kw["silent"] = True

        target_chat = buf.tg_chat
        try:
            sent_list = await self.bot.send_file(target_chat, files, caption=caption, **send_kw)
        except _TRANSIENT_ERRORS as exc:
            for item in valid_items:
                self.store.enqueue_outbox(
                    session_key=thread_id,
                    kind="message.created",
                    payload={"type": "message.created", "data": item},
                    dedupe_key=f"message.created:{thread_id}:{item.get('msg_uid') or item.get('svr_id')}",
                    next_retry_at=time.time() + float(getattr(exc, "seconds", 5.0)),
                    last_error=str(exc),
                )
            return
        except Exception as exc:
            if buf.tg_topic > 0 and _is_topic_deleted_error(exc):
                is_oa = self.is_official_account_thread(thread_id, first)
                fallback_name = str(first.get("sender_name") or "") if not is_group else thread_id
                target_chat, new_topic = await self._recreate_deleted_topic(
                    thread_id,
                    is_group=is_group,
                    is_official_account=is_oa,
                    fallback_name=fallback_name,
                )
                for bio in files:
                    bio.seek(0)
                if new_topic > 0:
                    send_kw["reply_to"] = new_topic
                sent_list = await self.bot.send_file(target_chat, files, caption=caption, **send_kw)
            else:
                raise

        sent_msgs = sent_list if isinstance(sent_list, list) else [sent_list]
        for msg_obj, item in zip(sent_msgs, valid_items, strict=False):
            item_svr = str(item.get("svr_id") or "")
            self._record_tg_msg(
                msg_obj,
                tg_chat=target_chat,
                thread_id=thread_id,
                msg_uid=str(item.get("msg_uid") or ""),
                svr_id=item_svr,
                sender_name=str(item.get("sender_name") or ""),
                snippet_text="[媒体]",
            )
            if bool(item.get("is_sender")) and item_svr:
                self.store.add_sent(thread_id, item_svr)

    # --- message.revoked --------------------------------------------------
    async def _handle_message_revoked(self, data: dict[str, Any]) -> None:
        thread_id = str(data.get("thread_id") or "").strip()
        svr_id = str(data.get("svr_id") or "").strip()
        replace_text = str(data.get("replace_text") or "")
        if not thread_id or self.is_skipped_thread(thread_id):
            return
        if svr_id and (thread_id, svr_id) in self._tg_recalls:
            self._tg_recalls.discard((thread_id, svr_id))
            return

        hit = self.store.tg_for_wx(thread_id, None, svr_id, side="bot") if svr_id else None
        notice = format_revoke_notice(replace_text)
        if hit:
            tg_chat, tg_msg = hit
            await self.bot.send_message(tg_chat, notice, reply_to=tg_msg, parse_mode="html")
            return

        # Fall back to thread's bound chat/topic if original message wasn't mapped
        existing_topic = self.store.topic_for_thread(thread_id)
        if existing_topic:
            chat_id, topic_id = existing_topic
            kw: dict[str, Any] = {"parse_mode": "html"}
            if topic_id > 0:
                kw["reply_to"] = topic_id
            await self.bot.send_message(chat_id, notice, **kw)
            return
        existing_chat = self.store.chat_for_thread(thread_id)
        if existing_chat is not None:
            await self.bot.send_message(existing_chat, notice, parse_mode="html")

    # --- outgoing TG -> WeChat --------------------------------------------
    def resolve_thread_for_tg(self, tg_chat: int, tg_topic: int = 0) -> str | None:
        if tg_topic > 0:
            hit = self.store.thread_for_topic(tg_chat, tg_topic)
            if hit:
                return hit
        # In a forum supergroup (`forum_chat` / `oa_forum_chat`), General topic (0) is NOT bound unless explicitly linked
        hit = self.store.thread_for_topic(tg_chat, 0)
        if hit:
            return hit
        return self.store.thread_for_chat(tg_chat)

    async def _extract_group_mentions(self, thread_id: str, text: str) -> list[dict[str, str]]:
        if not thread_id.endswith("@chatroom") or "@" not in text:
            return []
        members = await self.get_group_members(thread_id)
        if not members:
            return []

        mentions: list[dict[str, str]] = []
        seen: set[str] = set()
        # Longest display names first to handle spaces in display names accurately
        candidates = sorted(
            members,
            key=lambda m: max(len(str(m.get("display_name") or "")), len(str(m.get("nickname") or ""))),
            reverse=True,
        )
        for m in candidates:
            wxid = str(m.get("wxid") or "").strip()
            if not wxid or wxid in seen:
                continue
            disp = str(m.get("display_name") or m.get("nickname") or "").strip()
            nick = str(m.get("nickname") or "").strip()
            matched_name = ""
            if disp and f"@{disp}" in text:
                matched_name = disp
            elif nick and f"@{nick}" in text:
                matched_name = nick
            if matched_name:
                seen.add(wxid)
                mentions.append({"wxid": wxid, "display_name": disp or matched_name})
        return mentions

    def _build_reply_quote_prefix(
        self,
        tg_chat: int,
        reply_to_msg_id: int | None,
        *,
        reply_sender_name: str = "",
        reply_text: str = "",
    ) -> str:
        if not reply_to_msg_id:
            return ""
        # Ensure we don't treat the forum topic root message itself as a quote reply
        if self.store.thread_for_topic(tg_chat, reply_to_msg_id) is not None:
            return ""
        snippet = self._msg_snippets.get((tg_chat, int(reply_to_msg_id)))
        mapped = self.store.wx_entry_for_tg(tg_chat, int(reply_to_msg_id), side="user")
        if snippet is None and mapped is None and not reply_text:
            return ""
        who = (snippet[0] if snippet and snippet[0] else reply_sender_name) or "对方"
        excerpt = (snippet[1] if snippet and snippet[1] else reply_text) or "[消息]"
        return build_wechat_quote_prefix(who, excerpt)

    def _resolve_reply_wx_target(
        self,
        tg_chat: int,
        thread_id: str,
        reply_to_msg_id: int | None,
    ) -> tuple[str, str]:
        """Resolve `(wx_msg_uid, wx_svr_id)` for native WeChat `49/57` quote reply when mapped."""
        if not reply_to_msg_id or not self.config.native_quote_reply:
            return ("", "")
        if self.store.thread_for_topic(tg_chat, int(reply_to_msg_id)) is not None:
            return ("", "")
        entry = self.store.wx_entry_for_tg(tg_chat, int(reply_to_msg_id), side="bot") or self.store.wx_entry_for_tg(
            tg_chat, int(reply_to_msg_id), side="user"
        )
        if not entry or entry[0] != thread_id:
            return ("", "")
        return (str(entry[1] or ""), str(entry[2] or ""))

    def _normalize_outgoing_text(self, text: str) -> str:
        if self.config.emoji_to_wechat:
            return convert_unicode_to_wechat_emojis(text or "")
        return text or ""

    def _classify_outgoing_wx_media(
        self,
        media_kind: str,
        media_mime: str,
        media_filename: str,
        media_bytes: bytes,
    ) -> tuple[str, str]:
        if media_kind == "photo":
            wx_kind = "image"
        elif media_kind == "video":
            wx_kind = "video"
        elif is_static_image_document(media_mime, media_filename, media_bytes):
            wx_kind = "image"
        else:
            wx_kind = "file"
        fname = media_filename or (
            "photo.jpg" if wx_kind == "image" else ("video.mp4" if wx_kind == "video" else "file.bin")
        )
        return wx_kind, fname

    def _record_outgoing_wx_mapping(
        self,
        *,
        tg_chat: int,
        tg_msg_id: int,
        side: str,
        thread_id: str,
        msg_uid: str,
        svr_id: str,
        text: str = "",
    ) -> None:
        if svr_id:
            self.store.add_sent(thread_id, svr_id)
        self.store.map_message(tg_chat, side, tg_msg_id, thread_id, msg_uid or None, svr_id or None)
        if int(tg_chat) < -1000000000000:
            other_side = "bot" if side == "user" else "user"
            self.store.map_message(tg_chat, other_side, tg_msg_id, thread_id, msg_uid or None, svr_id or None)
        if text:
            self._msg_snippets[(tg_chat, tg_msg_id)] = ("我", text)

    def _register_album_retry(
        self,
        *,
        tg_chat: int,
        tg_topic: int,
        thread_id: str,
        entries: list[_TgOutAlbumEntry],
        batch_items: list[dict[str, Any]],
        caption: str = "",
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> str:
        tok = secrets.token_urlsafe(8)[:12]
        self._album_retries[tok] = {
            "tg_chat": int(tg_chat),
            "tg_topic": int(tg_topic),
            "thread_id": thread_id,
            "entries": list(entries),
            "batch_items": list(batch_items),
            "caption": caption,
            "quote_prefix": quote_prefix,
            "mentions": list(mentions or []),
        }
        while len(self._album_retries) > self._album_retries_cap:
            self._album_retries.popitem(last=False)
        return tok

    async def _enqueue_tg_outgoing_album_item(
        self,
        *,
        grouped_id: str,
        thread_id: str,
        tg_chat: int,
        tg_topic: int,
        entry: _TgOutAlbumEntry,
    ) -> None:
        key = (int(tg_chat), int(tg_topic))
        existing = self._tg_out_albums.get(key)
        if existing is not None and (existing.grouped_id != grouped_id or existing.thread_id != thread_id):
            await self.flush_tg_outgoing_album(tg_chat, tg_topic)
            existing = None

        now = time.monotonic()
        if existing is None:
            buf = _TgOutAlbumBuffer(
                grouped_id=grouped_id,
                thread_id=thread_id,
                tg_chat=int(tg_chat),
                tg_topic=int(tg_topic),
                started_at=now,
            )
            self._tg_out_albums[key] = buf
        else:
            buf = existing

        buf.items.append(entry)
        if buf.task and not buf.task.done():
            buf.task.cancel()
        buf.task = None

        if len(buf.items) >= 10:
            self._spawn_tg_out_album_flush(key, buf)
            return

        debounce = max(0.01, float(self.config.tg_album_window_sec))
        max_wait = max(debounce, float(self.config.tg_album_max_wait_sec))
        remaining = max(0.0, max_wait - (now - buf.started_at))
        delay = min(debounce, remaining)

        async def _delayed(target_buf: _TgOutAlbumBuffer = buf, wait_s: float = delay) -> None:
            try:
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                if self._tg_out_albums.get(key) is target_buf:
                    self._tg_out_albums.pop(key, None)
                    target_buf.task = None
                    await self._run_tg_out_album_serialized(key, target_buf)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("Outgoing Telegram album batch failed for %s -> %s", tg_chat, thread_id)

        task = asyncio.create_task(_delayed())
        buf.task = task
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _spawn_tg_out_album_flush(self, key: tuple[int, int], buf: _TgOutAlbumBuffer) -> asyncio.Task[Any]:
        if self._tg_out_albums.get(key) is buf:
            self._tg_out_albums.pop(key, None)
        if buf.task and not buf.task.done():
            buf.task.cancel()
        buf.task = None
        task = asyncio.create_task(self._run_tg_out_album_serialized(key, buf))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def flush_tg_outgoing_album(self, tg_chat: int, tg_topic: int = 0) -> None:
        """Flush any buffered or in-flight outgoing Telegram album for `(tg_chat, tg_topic)` to preserve ordering."""
        key = (int(tg_chat), int(tg_topic))
        buf = self._tg_out_albums.pop(key, None)
        if buf is not None:
            if buf.task and not buf.task.done() and buf.task is not asyncio.current_task():
                buf.task.cancel()
            buf.task = None
            await self._run_tg_out_album_serialized(key, buf)
            return
        inflight = self._tg_out_album_inflight.get(key)
        if inflight is not None and not inflight.done() and inflight is not asyncio.current_task():
            with contextlib.suppress(Exception):
                await asyncio.shield(inflight)

    async def _run_tg_out_album_serialized(self, key: tuple[int, int], buf: _TgOutAlbumBuffer) -> None:
        lock = self._tg_out_album_locks.setdefault(key, asyncio.Lock())
        cur = asyncio.current_task()
        if cur is not None:
            self._tg_out_album_inflight[key] = cur
        try:
            async with lock:
                await self._deliver_tg_outgoing_album(buf)
        finally:
            if self._tg_out_album_inflight.get(key) is cur:
                self._tg_out_album_inflight.pop(key, None)
            if not lock.locked() and key not in self._tg_out_albums and key not in self._tg_out_album_inflight:
                self._tg_out_album_locks.pop(key, None)

    async def _deliver_tg_outgoing_album(self, buf: _TgOutAlbumBuffer) -> dict[str, Any] | None:
        entries = sorted(buf.items, key=lambda e: int(e.tg_msg_id))
        if not entries:
            return None

        # Single-item fallback: send through standard single-item media path
        if len(entries) == 1:
            one = entries[0]
            raw_bytes = one.media_bytes
            if raw_bytes is None and one.download_fn is not None:
                raw_bytes = await one.download_fn()
            return await self.handle_tg_outgoing(
                tg_chat=buf.tg_chat,
                tg_msg_id=one.tg_msg_id,
                text=one.text,
                tg_topic=buf.tg_topic,
                reply_to_msg_id=one.reply_to_msg_id,
                reply_sender_name=one.reply_sender_name,
                reply_text=one.reply_text,
                media_kind=one.media_kind,
                media_bytes=raw_bytes,
                media_filename=one.media_filename,
                media_mime=one.media_mime,
                side=one.side,
                grouped_id=None,
            )

        ready_entries: list[_TgOutAlbumEntry] = []
        batch_items: list[dict[str, Any]] = []
        for entry in entries:
            raw = entry.media_bytes
            if raw is None and entry.download_fn is not None:
                try:
                    raw = await entry.download_fn()
                except Exception as exc:
                    log.warning("Failed downloading TG album item %s: %s", entry.tg_msg_id, exc)
                    continue
            if raw is None:
                continue
            entry.media_bytes = raw
            wx_kind, fname = self._classify_outgoing_wx_media(
                entry.media_kind,
                entry.media_mime,
                entry.media_filename,
                raw,
            )
            ready_entries.append(entry)
            batch_items.append({"data": raw, "filename": fname, "kind": wx_kind})

        if not batch_items:
            return None

        caption_parts = [self._normalize_outgoing_text(e.text.strip()) for e in ready_entries if e.text.strip()]
        combined_caption = "\n".join(p for p in caption_parts if p)
        quote_prefix = ""
        for e in ready_entries:
            if e.reply_to_msg_id:
                quote_prefix = self._build_reply_quote_prefix(
                    buf.tg_chat,
                    e.reply_to_msg_id,
                    reply_sender_name=e.reply_sender_name,
                    reply_text=e.reply_text,
                )
                if quote_prefix:
                    break
        mentions = await self._extract_group_mentions(buf.thread_id, combined_caption) if combined_caption else []

        return await self._execute_album_batch_send(
            tg_chat=buf.tg_chat,
            tg_topic=buf.tg_topic,
            thread_id=buf.thread_id,
            entries=ready_entries,
            batch_items=batch_items,
            caption=combined_caption,
            quote_prefix=quote_prefix,
            mentions=mentions,
        )

    async def _execute_album_batch_send(
        self,
        *,
        tg_chat: int,
        tg_topic: int,
        thread_id: str,
        entries: list[_TgOutAlbumEntry],
        batch_items: list[dict[str, Any]],
        caption: str = "",
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any] | None:
        first_msg_id = entries[0].tg_msg_id
        inflight_ev = self._begin_inflight_send(thread_id)
        try:
            res = await self.wechat.send_media_batch(
                thread_id,
                batch_items,
                caption=caption,
                quote_prefix=quote_prefix,
                mentions=mentions,
            )
            confirmed = list(res.get("items") or [])
            for entry, hit in zip(entries, confirmed, strict=False):
                self._record_outgoing_wx_mapping(
                    tg_chat=tg_chat,
                    tg_msg_id=entry.tg_msg_id,
                    side=entry.side,
                    thread_id=thread_id,
                    msg_uid=str(hit.get("msg_uid") or ""),
                    svr_id=str(hit.get("svr_id") or ""),
                    text=entry.text,
                )

            cap_res = res.get("caption_result")
            if isinstance(cap_res, dict) and cap_res.get("svr_id"):
                self.store.add_sent(thread_id, str(cap_res["svr_id"]))

            confirmed_n = len(confirmed)
            total_n = len(entries)
            if bool(res.get("partial")) or confirmed_n < total_n:
                rem_entries = entries[confirmed_n:]
                rem_items = batch_items[confirmed_n:]
                rem_count = len(rem_items)
                tok = self._register_album_retry(
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    thread_id=thread_id,
                    entries=rem_entries,
                    batch_items=rem_items,
                    caption=caption if not cap_res else "",
                    quote_prefix=quote_prefix if not cap_res else "",
                    mentions=mentions if not cap_res else None,
                )
                await self.bot.send_message(
                    tg_chat,
                    f"⚠️ <b>相册批量发送部分完成</b>：成功 {confirmed_n} 项，未确认 {rem_count} 项。",
                    reply_to=rem_entries[0].tg_msg_id if rem_entries else first_msg_id,
                    buttons=[[Button.inline(f"🔄 重试未发送项 ({rem_count})", f"{ALBUM_RETRY_CALLBACK_PREFIX}{tok}")]],
                    parse_mode="html",
                )
            return res
        except TargetMismatchError as exc:
            await self.bot.send_message(
                tg_chat,
                f"⛔ 相册发送已中止（防发错群校验未通过）：<code>{escape_html(exc.message)}</code>",
                reply_to=first_msg_id,
                parse_mode="html",
            )
            return None
        except WeChatdError as exc:
            rem_count = len(batch_items)
            tok = self._register_album_retry(
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                thread_id=thread_id,
                entries=entries,
                batch_items=batch_items,
                caption=caption,
                quote_prefix=quote_prefix,
                mentions=mentions,
            )
            await self.bot.send_message(
                tg_chat,
                f"❌ 相册发送到微信失败：<code>{escape_html(exc.message)}</code>",
                reply_to=first_msg_id,
                buttons=[[Button.inline(f"🔄 重试发送相册 ({rem_count})", f"{ALBUM_RETRY_CALLBACK_PREFIX}{tok}")]],
                parse_mode="html",
            )
            return None
        finally:
            self._end_inflight_send(thread_id, inflight_ev)

    async def handle_album_retry_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `[🔄 重试未发送项 (N)]` inline button clicks (`wxmb:<token>`)."""
        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(ALBUM_RETRY_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        owner = self.store.owner
        if owner is not None and (sender_id is None or int(sender_id) != int(owner)):
            return {"status": "forbidden", "toast": "⛔ 无权操作此重试按钮", "alert": True}

        tok = raw[len(ALBUM_RETRY_CALLBACK_PREFIX) :].strip()
        rec = self._album_retries.get(tok)
        if rec is None:
            return {"status": "expired", "toast": "⚠️ 该相册重试缓存已过期，请重新发送", "alert": True}
        if tok in self._album_retry_inflight:
            return {"status": "busy", "toast": "⏳ 正在重试发送中，请稍候…"}

        self._album_retry_inflight.add(tok)
        try:
            entries: list[_TgOutAlbumEntry] = list(rec["entries"])
            batch_items: list[dict[str, Any]] = list(rec["batch_items"])
            thread_id = str(rec["thread_id"])
            tg_chat = int(rec["tg_chat"])
            caption = str(rec.get("caption") or "")
            quote_prefix = str(rec.get("quote_prefix") or "")
            mentions = list(rec.get("mentions") or [])

            inflight_ev = self._begin_inflight_send(thread_id)
            try:
                res = await self.wechat.send_media_batch(
                    thread_id,
                    batch_items,
                    caption=caption,
                    quote_prefix=quote_prefix,
                    mentions=mentions,
                )
            finally:
                self._end_inflight_send(thread_id, inflight_ev)

            confirmed = list(res.get("items") or [])
            for entry, hit in zip(entries, confirmed, strict=False):
                self._record_outgoing_wx_mapping(
                    tg_chat=tg_chat,
                    tg_msg_id=entry.tg_msg_id,
                    side=entry.side,
                    thread_id=thread_id,
                    msg_uid=str(hit.get("msg_uid") or ""),
                    svr_id=str(hit.get("svr_id") or ""),
                    text=entry.text,
                )
            cap_res = res.get("caption_result")
            if isinstance(cap_res, dict) and cap_res.get("svr_id"):
                self.store.add_sent(thread_id, str(cap_res["svr_id"]))

            confirmed_n = len(confirmed)
            total_n = len(entries)
            edit_fn = getattr(self.bot, "edit_message", None)
            if not bool(res.get("partial")) and confirmed_n >= total_n:
                self._album_retries.pop(tok, None)
                done_text = f"✅ <b>剩余 {confirmed_n} 项相册媒体已补发成功</b>"
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, done_text, buttons=None, parse_mode="html")
                return {"status": "retried_ok", "toast": "✅ 相册已补发成功"}

            # Still partial: keep only remaining unconfirmed items in token
            rec["entries"] = entries[confirmed_n:]
            rec["batch_items"] = batch_items[confirmed_n:]
            if cap_res:
                rec["caption"] = ""
                rec["quote_prefix"] = ""
                rec["mentions"] = []
            rem_left = len(rec["batch_items"])
            if callable(edit_fn):
                with contextlib.suppress(Exception):
                    await edit_fn(
                        chat_id,
                        msg_id,
                        f"⚠️ <b>补发部分完成</b>：本次成功 {confirmed_n} 项，仍余 {rem_left} 项未确认。",
                        buttons=[[Button.inline(f"🔄 继续重试 ({rem_left})", f"{ALBUM_RETRY_CALLBACK_PREFIX}{tok}")]],
                        parse_mode="html",
                    )
            return {"status": "partial", "toast": f"⚠️ 仍余 {rem_left} 项未确认"}
        except WeChatdError as exc:
            return {"status": "error", "toast": f"❌ 重试失败：{exc.message[:40]}", "alert": True}
        finally:
            self._album_retry_inflight.discard(tok)

    async def handle_tg_outgoing(
        self,
        *,
        tg_chat: int,
        tg_msg_id: int,
        text: str = "",
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        reply_sender_name: str = "",
        reply_text: str = "",
        media_kind: str | None = None,  # photo | sticker | video | document | voice | location
        media_bytes: bytes | None = None,
        media_filename: str = "",
        media_mime: str = "",
        voice_duration: float = 0.0,
        location: tuple[float, float, str] | tuple[float, float, str, str] | None = None,
        side: str = "user",
        grouped_id: str | int | None = None,
    ) -> dict[str, Any] | None:
        """Forward an outgoing Telegram message to WeChat via `wechatd` with echo dedup guard."""
        # Internal note: messages starting with `//` stay strictly in Telegram
        if (text or "").lstrip().startswith("//"):
            return None

        thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
        if not thread_id:
            return None

        gid_clean = str(grouped_id).strip() if grouped_id is not None else ""
        if (
            gid_clean
            and self.config.tg_album_window_sec > 0
            and media_kind in ("photo", "video", "document")
            and media_bytes is not None
        ):
            await self._enqueue_tg_outgoing_album_item(
                grouped_id=gid_clean,
                thread_id=thread_id,
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                entry=_TgOutAlbumEntry(
                    tg_msg_id=int(tg_msg_id),
                    side=side,
                    media_kind=media_kind,
                    media_bytes=media_bytes,
                    media_filename=media_filename,
                    media_mime=media_mime,
                    text=text,
                    reply_to_msg_id=reply_to_msg_id,
                    reply_sender_name=reply_sender_name,
                    reply_text=reply_text,
                ),
            )
            return {"status": "buffered_album", "grouped_id": gid_clean}

        # Preserve ordering: flush any buffered outgoing album or forward batch for this chat/topic before sending
        if (int(tg_chat), int(tg_topic)) in self._tg_out_albums or (int(tg_chat), int(tg_topic)) in self._tg_out_album_inflight:
            await self.flush_tg_outgoing_album(tg_chat, tg_topic)
        if self.forwards.has_pending(tg_chat, tg_topic):
            await self.flush_tg_forwards(tg_chat, tg_topic)

        inflight_ev = self._begin_inflight_send(thread_id)
        try:
            res: dict[str, Any] | None = None
            norm_caption = self._normalize_outgoing_text(text)
            if media_kind == "location" and location is not None:
                loc_text = await self.format_outgoing_location(location)
                if norm_caption:
                    loc_text = f"{loc_text}\n{norm_caption}"
                quote_prefix = self._build_reply_quote_prefix(
                    tg_chat,
                    reply_to_msg_id,
                    reply_sender_name=reply_sender_name,
                    reply_text=reply_text,
                )
                r_uid, r_svr = self._resolve_reply_wx_target(tg_chat, thread_id, reply_to_msg_id)
                loc_kw: dict[str, Any] = {"quote_prefix": quote_prefix}
                if r_uid:
                    loc_kw["reply_msg_uid"] = r_uid
                if r_svr:
                    loc_kw["reply_svr_id"] = r_svr
                res = await self.wechat.send_text(thread_id, loc_text, **loc_kw)
            elif media_kind == "voice" and media_bytes is not None:
                res = await self._send_outgoing_voice(
                    thread_id,
                    media_bytes,
                    voice_duration=voice_duration,
                    caption=norm_caption,
                )
            elif media_kind == "sticker" and media_bytes is not None:
                conv_bytes, conv_name, wx_kind = await tg_sticker_to_png_or_gif(
                    media_bytes, media_mime, ffmpeg_bin=self.ffmpeg_bin,
                )
                res = await self.wechat.send_media(
                    thread_id, wx_kind, conv_bytes, filename=conv_name, caption=norm_caption,
                )
            elif media_kind in ("photo", "video", "document") and media_bytes is not None:
                if media_kind == "photo":
                    wx_kind = "image"
                elif media_kind == "video":
                    wx_kind = "video"
                elif is_static_image_document(media_mime, media_filename, media_bytes):
                    # Telegram "Send as File" static raster image (<= 25 MiB) -> deliver as lossless WeChat image!
                    wx_kind = "image"
                else:
                    wx_kind = "file"
                fname = media_filename or (
                    "photo.jpg" if wx_kind == "image" else ("video.mp4" if wx_kind == "video" else "file.bin")
                )
                res = await self.wechat.send_media(
                    thread_id, wx_kind, media_bytes, filename=fname, caption=norm_caption,
                )
            else:
                out_text = norm_caption
                quote_prefix = self._build_reply_quote_prefix(
                    tg_chat,
                    reply_to_msg_id,
                    reply_sender_name=reply_sender_name,
                    reply_text=reply_text,
                )
                r_uid, r_svr = self._resolve_reply_wx_target(tg_chat, thread_id, reply_to_msg_id)
                mentions = await self._extract_group_mentions(thread_id, out_text)
                txt_kw: dict[str, Any] = {
                    "quote_prefix": quote_prefix,
                    "mentions": mentions,
                }
                if r_uid:
                    txt_kw["reply_msg_uid"] = r_uid
                if r_svr:
                    txt_kw["reply_svr_id"] = r_svr
                res = await self.wechat.send_text(
                    thread_id,
                    out_text,
                    **txt_kw,
                )
                if reply_to_msg_id:
                    self._outgoing_reply_ctx[(int(tg_chat), int(tg_msg_id))] = (
                        int(reply_to_msg_id),
                        reply_sender_name,
                        reply_text,
                    )
                    while len(self._outgoing_reply_ctx) > 500:
                        self._outgoing_reply_ctx.popitem(last=False)

            if res:
                svr_id = str(res.get("svr_id") or "")
                msg_uid = str(res.get("msg_uid") or "")
                if svr_id:
                    self.store.add_sent(thread_id, svr_id)
                self.store.map_message(tg_chat, side, tg_msg_id, thread_id, msg_uid or None, svr_id or None)
                if int(tg_chat) < -1000000000000:
                    other_side = "bot" if side == "user" else "user"
                    self.store.map_message(tg_chat, other_side, tg_msg_id, thread_id, msg_uid or None, svr_id or None)
                if text:
                    self._msg_snippets[(tg_chat, tg_msg_id)] = ("我", text)
            return res
        except TargetMismatchError as exc:
            await self.bot.send_message(
                tg_chat,
                f"⛔ 发送已中止（防发错群校验未通过）：<code>{escape_html(exc.message)}</code>",
                reply_to=tg_msg_id,
                parse_mode="html",
            )
            return None
        except WeChatdError as exc:
            await self.bot.send_message(
                tg_chat,
                f"❌ 发送到微信失败：<code>{escape_html(exc.message)}</code>",
                reply_to=tg_msg_id,
                parse_mode="html",
            )
            return None
        finally:
            self._end_inflight_send(thread_id, inflight_ev)

    async def _send_outgoing_voice(
        self,
        thread_id: str,
        media_bytes: bytes,
        *,
        voice_duration: float = 0.0,
        caption: str = "",
    ) -> dict[str, Any]:
        """Send an outgoing TG voice note as native WeChat voice bar(s), falling back to `.m4a`/`.mp3`."""
        if self.voice_send_hook is not None:
            hook_res = await self.voice_send_hook.send_voice(thread_id, media_bytes, voice_duration)
            if hook_res is not None:
                return hook_res

        max_native_sec = float(self.config.native_voice_max_sec)
        within_duration_cap = max_native_sec <= 0 or voice_duration <= max_native_sec

        if self.config.native_voice_out and within_duration_cap:
            sent_any_segment = False
            try:
                segments = await tg_voice_to_wav_segments(media_bytes, ffmpeg_bin=self.ffmpeg_bin)
                total_seg_dur = sum(dur for _, dur in segments)
                if max_native_sec <= 0 or total_seg_dur <= max_native_sec + 2.0:
                    last_res: dict[str, Any] | None = None
                    for idx, (seg_wav, _seg_dur) in enumerate(segments):
                        seg_res = await self.wechat.send_voice(
                            thread_id,
                            seg_wav,
                            filename=f"voice_{idx + 1}.wav",
                        )
                        sent_any_segment = True
                        seg_svr = str(seg_res.get("svr_id") or "")
                        if seg_svr:
                            self.store.add_sent(thread_id, seg_svr)
                        last_res = seg_res

                    if caption.strip():
                        cap_res = await self.wechat.send_text(
                            thread_id,
                            self._normalize_outgoing_text(caption.strip()),
                        )
                        cap_svr = str(cap_res.get("svr_id") or "")
                        if cap_svr:
                            self.store.add_sent(thread_id, cap_svr)

                    if last_res is not None:
                        return last_res
            except (VoiceUnavailableError, MediaConversionError) as exc:
                if sent_any_segment:
                    raise
                log.warning(
                    "Native WeChat voice bar unavailable (%s); falling back to .%s file attachment",
                    exc,
                    self.config.voice_out_format,
                )

        audio_bytes, audio_name = await tg_voice_to_audio_file(
            media_bytes,
            fmt=self.config.voice_out_format,
            ffmpeg_bin=self.ffmpeg_bin,
        )
        return await self.wechat.send_media(
            thread_id,
            "file",
            audio_bytes,
            filename=audio_name,
            caption=caption,
        )

    # --- manual 1v1 red-packet & transfer claim callbacks -----------------
    def _register_pay_claim_token(
        self,
        *,
        thread_id: str,
        kind: str,
        svr_id: str,
        msg_uid: str,
        hint_texts: list[str],
        base_html: str,
        card_meta: dict[str, Any] | None = None,
    ) -> str:
        tok = secrets.token_urlsafe(9)[:12]
        record: dict[str, Any] = {
            "thread_id": thread_id,
            "kind": kind,
            "svr_id": svr_id,
            "msg_uid": msg_uid,
            "hint_texts": hint_texts[:6],
            "base_html": base_html,
            "claimed": False,
        }
        if card_meta:
            record["card_meta"] = card_meta
        self.store.set(f"pay:{tok}", json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        return tok

    async def _render_settled_pay_card(self, kind: str, card_meta: dict[str, Any]) -> io.BytesIO | None:
        if kind == "transfer":
            png = await asyncio.to_thread(
                render_transfer_card,
                amount_text=str(card_meta.get("amount_text") or "") or None,
                status="accepted",
                outgoing=bool(card_meta.get("outgoing")),
                memo=str(card_meta.get("memo") or "") or None,
            )
            fname = "transfer_settled.png"
        else:
            png = await asyncio.to_thread(
                render_red_packet_card,
                title=str(card_meta.get("title") or "") or None,
                status="opened",
                is_group=bool(card_meta.get("is_group")),
            )
            fname = "red_packet_settled.png"
        if png is None:
            return None
        buf = io.BytesIO(png)
        buf.name = fname
        return buf

    async def handle_voice_stt_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `[📝 转文字]` inline button clicks on bridged WeChat voice notes."""
        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(VOICE_STT_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        owner = self.store.owner
        if owner is not None and (sender_id is None or int(sender_id) != int(owner)):
            return {"status": "forbidden", "toast": "⛔ 仅主人账号可使用语音转文字"}

        action = raw[len(VOICE_STT_CALLBACK_PREFIX) :].strip()
        msg_key = (int(chat_id), int(msg_id))
        if action == "busy" or msg_key in self._stt_inflight:
            return {"status": "busy", "toast": "⏳ 正在微信中转写该语音，请稍候…"}

        entry = self.store.wx_entry_for_tg(int(chat_id), int(msg_id), side="bot") or self.store.wx_entry_for_tg(
            int(chat_id), int(msg_id), side="user"
        )
        if not entry:
            return {"status": "not_found", "toast": "⚠️ 找不到该语音对应的微信消息记录", "alert": True}

        thread_id, msg_uid_opt, svr_id_opt = entry
        msg_uid = str(msg_uid_opt or "")
        svr_id = str(svr_id_opt or "")
        if not thread_id or (not msg_uid and not svr_id):
            return {"status": "not_found", "toast": "⚠️ 找不到该语音对应的微信消息标识", "alert": True}

        header_html = self._voice_headers.get(msg_key)
        if header_html is None:
            header_html = await self._recover_voice_header_html(int(chat_id), int(msg_id))

        run_buttons = [[Button.inline("📝 转文字", f"{VOICE_STT_CALLBACK_PREFIX}run")]]
        busy_buttons = [[Button.inline("⏳ 转写中…", f"{VOICE_STT_CALLBACK_PREFIX}busy")]]
        edit_fn = getattr(self.bot, "edit_message", None)

        self._stt_inflight.add(msg_key)
        try:
            if callable(edit_fn):
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, msg_id, header_html, buttons=busy_buttons, parse_mode="html")

            try:
                res = await self.wechat.transcribe_voice(thread_id, msg_uid=msg_uid, svr_id=svr_id)
            except WeChatdError as exc:
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, header_html, buttons=run_buttons, parse_mode="html")
                return {
                    "status": "error",
                    "error": exc.code,
                    "toast": f"⚠️ {exc.message}",
                    "alert": True,
                }
            except Exception as exc:
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, header_html, buttons=run_buttons, parse_mode="html")
                return {
                    "status": "error",
                    "toast": f"⚠️ 语音转文字请求失败：{exc}",
                    "alert": True,
                }

            status = str(res.get("status") or "")
            tr_text = str(res.get("text") or "").strip()
            if status != "done" or not tr_text:
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, header_html, buttons=run_buttons, parse_mode="html")
                return {
                    "status": "failed",
                    "toast": "⚠️ 未识别到有效语音内容",
                    "alert": False,
                }

            prev_snip = self._msg_snippets.get(msg_key)
            self._msg_snippets[msg_key] = (prev_snip[0] if prev_snip else "", tr_text)

            bq = f"<blockquote>📝 {escape_html(tr_text)}</blockquote>"
            combined_html = f"{header_html}\n{bq}" if header_html else bq
            overflowed = _utf16_len_of_html(combined_html) > 1024

            if not overflowed and callable(edit_fn):
                try:
                    await edit_fn(chat_id, msg_id, combined_html, buttons=None, parse_mode="html")
                except Exception as exc:
                    err_u = f"{type(exc).__name__} {exc}".upper()
                    if "CAPTION_TOO_LONG" in err_u or "MEDIACAPTIONTOOLONG" in err_u:
                        overflowed = True
                    else:
                        log.warning("Failed to edit voice caption in-place (%s); falling back to silent reply", exc)
                        overflowed = True

            if overflowed:
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, header_html, buttons=None, parse_mode="html")
                await self._send_voice_transcript_replies(int(chat_id), int(msg_id), tr_text)

            self._voice_headers.pop(msg_key, None)
            return {"status": "done", "text": tr_text, "toast": ""}
        finally:
            self._stt_inflight.discard(msg_key)

    async def handle_pay_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle manual `[💸 确认收款]` / `[🧧 拆开红包]` inline button clicks from Telegram."""
        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(PAY_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        owner = self.store.owner
        if owner is not None and (sender_id is None or int(sender_id) != int(owner)):
            return {"status": "forbidden", "toast": "⛔ 无权操作此收款/红包按钮"}

        tok = raw[len(PAY_CALLBACK_PREFIX) :].strip()
        raw_rec = self.store.get(f"pay:{tok}") if tok else None
        if not raw_rec:
            return {"status": "expired", "toast": "⚠️ 该操作记录不存在或已过期"}

        try:
            rec = json.loads(raw_rec)
        except ValueError:
            return {"status": "expired", "toast": "⚠️ 操作记录损坏"}

        if rec.get("claimed"):
            return {"status": "already_claimed", "toast": "✅ 该笔款项已处理"}

        if tok in self._pay_inflight:
            return {"status": "busy", "toast": "⏳ 正在微信界面点击中，请稍候…"}

        self._pay_inflight.add(tok)
        try:
            kind = str(rec["kind"])
            res = await self.wechat.claim_payment(
                str(rec["thread_id"]),
                kind,
                svr_id=str(rec.get("svr_id") or ""),
                hint_texts=list(rec.get("hint_texts") or []),
            )
            status = str(res.get("status") or "unknown")
            base_html = str(rec.get("base_html") or "")
            card_meta = rec.get("card_meta") if isinstance(rec.get("card_meta"), dict) else {}
            is_image_card = bool(card_meta.get("is_image_card"))
            hdr_html = str(card_meta.get("header_html") or "").strip()

            if status == "claimed":
                rec["claimed"] = True
                self.store.set(f"pay:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
                summary = escape_html(str(res.get("summary") or res.get("message") or "已成功领取"))
                edit_fn = getattr(self.bot, "edit_message", None)
                if callable(edit_fn):
                    status_line = f"✅ <b>已操作成功</b>：{summary}"
                    edit_text = (f"{hdr_html}\n{status_line}".strip() if hdr_html else status_line) if is_image_card else f"{base_html}\n{status_line}"
                    edit_kw: dict[str, Any] = {"buttons": None, "parse_mode": "html"}
                    if is_image_card:
                        settled_buf = await self._render_settled_pay_card(kind, card_meta)
                        if settled_buf is not None:
                            edit_kw["file"] = settled_buf
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, edit_text, **edit_kw)
                return {"status": "claimed", "toast": "✅ 领取/收款成功"}

            if status == "already_processed":
                rec["claimed"] = True
                self.store.set(f"pay:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
                note = escape_html(str(res.get("message") or "该笔款项已被处理"))
                edit_fn = getattr(self.bot, "edit_message", None)
                if callable(edit_fn):
                    status_line = f"ℹ️ <b>状态</b>：{note}"
                    edit_text = (f"{hdr_html}\n{status_line}".strip() if hdr_html else status_line) if is_image_card else f"{base_html}\n{status_line}"
                    edit_kw = {"buttons": None, "parse_mode": "html"}
                    if is_image_card:
                        settled_buf = await self._render_settled_pay_card(kind, card_meta)
                        if settled_buf is not None:
                            edit_kw["file"] = settled_buf
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, edit_text, **edit_kw)
                return {"status": "already_processed", "toast": "ℹ️ 该笔款项已被处理"}

            edited = False
            edit_fn = getattr(self.bot, "edit_message", None)
            if callable(edit_fn):
                mobile_line = "📱 <b>请在手机上查看</b>"
                edit_text = (f"{hdr_html}\n{mobile_line}".strip() if hdr_html else mobile_line) if is_image_card else f"{base_html}\n{mobile_line}"
                with contextlib.suppress(Exception):
                    await edit_fn(
                        chat_id,
                        msg_id,
                        edit_text,
                        buttons=None,
                        parse_mode="html",
                    )
                    edited = True
            if not edited:
                await self.bot.send_message(
                    chat_id,
                    "📱 请在手机上查看",
                    reply_to=msg_id,
                    parse_mode="html",
                )
            return {"status": status, "toast": "📱 请在手机上查看", "alert": True}
        except TargetMismatchError as exc:
            await self.bot.send_message(
                chat_id,
                f"⛔ 操作已中止（防点错会话校验未通过）：<code>{escape_html(exc.message)}</code>",
                reply_to=msg_id,
                parse_mode="html",
            )
            return {"status": "target_mismatch", "toast": "⛔ 会话顶栏标题不匹配，已中止"}
        except WeChatdError as exc:
            await self.bot.send_message(
                chat_id,
                f"❌ 微信界面操作失败：<code>{escape_html(exc.message)}</code>",
                reply_to=msg_id,
                parse_mode="html",
            )
            return {"status": "error", "toast": f"❌ 操作失败：{exc.message[:40]}"}
        finally:
            self._pay_inflight.discard(tok)

    # --- remote WeChat message recall (/recall + TG MessageDeleted) -------
    @staticmethod
    def _recall_expired_msg(key_prefix: str) -> str:
        if key_prefix == "recall-del":
            return "已超过微信撤回时限（普通消息 2 分钟、文件 3 小时），微信端未撤回（仅从 Telegram 删除）"
        return "已超过微信撤回时限（普通消息 2 分钟、文件 3 小时），无法从微信撤回"

    @staticmethod
    def _recall_not_eligible_msg(key_prefix: str) -> str:
        if key_prefix == "recall-del":
            return "该类消息或会话不支持微信撤回，微信端未撤回（仅从 Telegram 删除）"
        return "该类消息或会话不支持微信撤回"

    def _claim_bounded_pair(
        self,
        cache: OrderedDict[tuple[int, int], None],
        chat_id: int,
        msg_id: int,
    ) -> bool:
        key = (int(chat_id), int(msg_id))
        if key in cache:
            return False
        cache[key] = None
        if len(cache) > self._handled_tg_msgs_cap:
            cache.popitem(last=False)
        return True

    def _topic_for_chat(self, chat_id: int, thread_id: str) -> int | None:
        top = self.store.topic_for_thread(thread_id)
        if top is not None and int(top[0]) == int(chat_id) and int(top[1]) > 0:
            return int(top[1])
        return None

    async def _recall_tg_msg(
        self,
        chat_id: int,
        tg_msg: int,
        thread_id: str,
        wx_msg: str | None,
        wx_server: str | None,
        key_prefix: str,
    ) -> tuple[bool, str]:
        _ = (chat_id, tg_msg)
        if not wx_msg and not wx_server:
            return False, "这条消息还没有可用的微信消息 ID，暂时无法撤回"

        tag = (thread_id, str(wx_server)) if wx_server else None
        if tag is not None:
            if len(self._tg_recalls) > 500:
                self._tg_recalls.clear()
            self._tg_recalls.add(tag)
        self._recent_tg_recall_threads[thread_id] = time.monotonic() + 15.0

        try:
            res = await self.wechat.revoke_message(
                thread_id,
                msg_uid=str(wx_msg or ""),
                svr_id=str(wx_server or ""),
            )
        except TargetMismatchError as exc:
            if tag is not None:
                self._tg_recalls.discard(tag)
            self._recent_tg_recall_threads.pop(thread_id, None)
            return False, f"撤回已中止（防点错会话校验未通过：{exc.message}）"
        except WeChatdError as exc:
            if tag is not None:
                self._tg_recalls.discard(tag)
            self._recent_tg_recall_threads.pop(thread_id, None)
            if exc.code == "recall_window_expired":
                return False, self._recall_expired_msg(key_prefix)
            if exc.code == "not_eligible":
                return False, self._recall_not_eligible_msg(key_prefix)
            if exc.code == "revoke_ui_failed":
                return False, exc.message
            return False, f"微信拒绝撤回（{exc.code}）"

        if res.get("revoked") or res.get("ok"):
            return True, "已从微信撤回"
        if tag is not None:
            self._tg_recalls.discard(tag)
        self._recent_tg_recall_threads.pop(thread_id, None)
        return False, "撤回状态未确认，请在手机微信确认"

    async def _delete_recalled_tg_msgs(
        self,
        chat_id: int,
        reply_id: int,
        cmd_msg_id: int | None,
        thread_id: str,
        wx_msg: str | None,
        wx_server: str | None,
    ) -> tuple[bool, int | None]:
        """Unmap and remove the recalled Telegram message(s) and triggering `/recall` command."""
        user_hit = self.store.tg_msgs_for_wx(thread_id, wx_msg, wx_server, side="user", tg_chat=chat_id)
        bot_hit = self.store.tg_msgs_for_wx(thread_id, wx_msg, wx_server, side="bot", tg_chat=chat_id)

        targets: list[int] = []
        for mid in (
            reply_id,
            *(user_hit[1] if user_hit else ()),
            *(bot_hit[1] if bot_hit else ()),
        ):
            if mid is not None and int(mid) not in targets:
                targets.append(int(mid))

        # Unmap BEFORE deleting in Telegram so the resulting MessageDeleted event never triggers a second recall!
        self.store.unmap_messages(chat_id, targets)

        to_delete = list(targets)
        if cmd_msg_id is not None and int(cmd_msg_id) not in to_delete:
            to_delete.append(int(cmd_msg_id))

        fallback_reply: int | None = targets[0] if targets else cmd_msg_id

        if self.user_ready and self.user is not None and hasattr(self.user, "delete_messages"):
            with contextlib.suppress(Exception):
                await self.user.delete_messages(chat_id, to_delete)
                return True, None

        if hasattr(self.bot, "delete_messages"):
            with contextlib.suppress(Exception):
                await self.bot.delete_messages(chat_id, to_delete)
                return True, None

        return False, fallback_reply

    def _schedule_delete_notice(self, chat_id: int, msg_id: int, delay: float) -> None:
        async def _drop() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                if hasattr(self.bot, "delete_messages"):
                    await self.bot.delete_messages(chat_id, [msg_id])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("Could not auto-delete recall notice %s in %s: %s", msg_id, chat_id, exc)

        task = asyncio.create_task(_drop())
        self._notice_tasks.add(task)
        task.add_done_callback(self._notice_tasks.discard)

    async def _send_recall_notice(
        self,
        chat_id: int,
        thread_id: str,
        info: str,
        *,
        tg_topic: int = 0,
        reply_to: int | None = None,
    ) -> None:
        topic = tg_topic if tg_topic > 0 else self._topic_for_chat(chat_id, thread_id)
        target = reply_to if reply_to is not None else topic
        kw: dict[str, Any] = {"silent": True}
        if target:
            kw["reply_to"] = target
        try:
            notice = await self.bot.send_message(chat_id, f"↩️ {info}", **kw)
        except Exception as exc:
            log.debug("Could not send recall notice in chat %s: %s", chat_id, exc)
            return
        notice_id = getattr(notice, "id", None)
        if notice_id is not None:
            self._schedule_delete_notice(chat_id, int(notice_id), float(self.config.recall_notice_ttl_sec))

    async def _report_recall_issue(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to: int | None = None,
        topic: int | None = None,
    ) -> None:
        target = reply_to if reply_to is not None else (topic if (topic and topic > 0) else None)
        kw: dict[str, Any] = {}
        if target is not None:
            kw["reply_to"] = target
        with contextlib.suppress(Exception):
            await self.bot.send_message(chat_id, f"⚠️ {text}", **kw)

    async def handle_recall_command(
        self,
        *,
        tg_chat: int,
        cmd_msg_id: int,
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        side: str = "user",
    ) -> dict[str, Any]:
        """Handle `/recall` (and `/revoke` alias) matching `wechat-telegram-bridge` UX."""
        if not self._claim_bounded_pair(self._handled_recall_cmds, tg_chat, cmd_msg_id):
            return {"status": "duplicate"}

        thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
        if not thread_id:
            noun = "话题" if tg_topic > 0 else "群"
            await self.bot.send_message(
                tg_chat,
                f"这个{noun}还没有绑定微信会话，发送 <code>/link</code> 绑定。",
                reply_to=cmd_msg_id,
                parse_mode="html",
            )
            return {"status": "unlinked"}

        effective_reply = (
            int(reply_to_msg_id)
            if (reply_to_msg_id is not None and int(reply_to_msg_id) > 0 and int(reply_to_msg_id) != int(tg_topic))
            else None
        )
        if not effective_reply:
            await self.bot.send_message(
                tg_chat,
                "请回复你要撤回的那条消息再发送 /recall",
                reply_to=cmd_msg_id,
            )
            return {"status": "no_reply"}

        alt_side = "bot" if side == "user" else "user"
        entry = self.store.wx_entry_for_tg(tg_chat, effective_reply, side=side) or self.store.wx_entry_for_tg(
            tg_chat, effective_reply, side=alt_side
        )
        if not entry:
            await self._report_recall_issue(
                tg_chat,
                "找不到这条消息对应的微信记录",
                reply_to=cmd_msg_id,
                topic=tg_topic,
            )
            return {"status": "not_mapped"}

        _, wx_msg, wx_server = entry
        ok, info = await self._recall_tg_msg(tg_chat, effective_reply, thread_id, wx_msg, wx_server, "recall-cmd")
        if ok:
            deleted, fallback_reply = await self._delete_recalled_tg_msgs(
                tg_chat,
                effective_reply,
                cmd_msg_id,
                thread_id,
                wx_msg,
                wx_server,
            )
            await self._send_recall_notice(
                tg_chat,
                thread_id,
                info,
                tg_topic=tg_topic,
                reply_to=None if deleted else fallback_reply,
            )
            return {"status": "recalled"}

        await self._report_recall_issue(tg_chat, info, reply_to=cmd_msg_id, topic=tg_topic)
        return {"status": "failed", "message": info}

    async def handle_tg_delete(
        self,
        deleted_ids: Sequence[int],
        *,
        chat_id: int | None = None,
        side: str = "user",
    ) -> bool:
        """Auto-recall on single-message Telegram deletion (enabled by default, matching `wechat-telegram-bridge`)."""
        if not self.config.auto_revoke_on_delete:
            return False
        ids = [int(x) for x in deleted_ids if x is not None]
        # Bulk deletions (including Telegram "Clear History") emit all deleted IDs together;
        # only recall when the user explicitly deletes a single message.
        if len(ids) != 1:
            return False

        tg_msg = ids[0]
        row = self.store.lookup_tg_delete(chat_id, tg_msg, side=side)
        if not row:
            return False
        resolved_chat, thread_id, wx_msg, wx_server = row
        if not self._claim_bounded_pair(self._handled_tg_deletes, resolved_chat, tg_msg):
            return False
        if not (wx_server and self.store.is_sent(thread_id, wx_server)):
            return False

        self.store.unmap_messages(resolved_chat, [tg_msg])
        topic = self._topic_for_chat(resolved_chat, thread_id)
        ok, info = await self._recall_tg_msg(resolved_chat, tg_msg, thread_id, wx_msg, wx_server, "recall-del")
        if ok:
            await self._send_recall_notice(resolved_chat, thread_id, info, tg_topic=topic or 0)
            return True

        await self._report_recall_issue(resolved_chat, info, topic=topic)
        return False

    # --- mobile session.read -> clear TG unread badge ---------------------
    async def _handle_session_read(self, data: dict[str, Any]) -> None:
        if not self.config.sync_read_to_tg or not self.user_ready or self.user is None:
            return
        thread_id = str(data.get("thread_id") or "").strip()
        if not thread_id or self.is_skipped_thread(thread_id):
            return

        is_oa = thread_id.startswith("gh_")
        topic_hit = self.store.topic_for_thread(thread_id)
        if topic_hit is not None and topic_hit[1] > 0 and (
            self.mode == "topics"
            or (is_oa and self.store.oa_forum_chat == topic_hit[0])
            or self.store.chat_for_thread(thread_id) is None
        ):
            tg_chat, tg_topic = topic_hit
            if callable(self.user):
                with contextlib.suppress(Exception):
                    await self.user(
                        functions.messages.ReadDiscussionRequest(
                            peer=tg_chat,
                            msg_id=tg_topic,
                            read_max_id=2**31 - 1,
                        )
                    )
                with contextlib.suppress(Exception):
                    await self.user(
                        functions.messages.ReadMentionsRequest(
                            peer=tg_chat,
                            top_msg_id=tg_topic,
                        )
                    )
            return

        chat_id = self.store.chat_for_thread(thread_id)
        if chat_id is None and topic_hit is not None and topic_hit[1] == 0:
            chat_id = topic_hit[0]
        if chat_id is None:
            return

        ack_fn = getattr(self.user, "send_read_acknowledge", None)
        if callable(ack_fn):
            with contextlib.suppress(Exception):
                await ack_fn(chat_id, max_id=0, clear_mentions=True)
                return
        if callable(self.user):
            with contextlib.suppress(Exception):
                await self.user(functions.messages.ReadHistoryRequest(peer=chat_id, max_id=0))

    # --- on-demand unlanded media fetch (`[📥 让微信下载并回传]`) ----------
    def _remember_unlanded_media(
        self,
        tg_chat: int,
        tg_msg_id: int,
        *,
        msg_type: str,
        filename: str,
        base_text: str,
    ) -> None:
        key = (int(tg_chat), int(tg_msg_id))
        self._unlanded_media_meta[key] = {
            "msg_type": msg_type,
            "filename": filename,
            "base_text": base_text,
        }
        self._unlanded_media_meta.move_to_end(key)
        while len(self._unlanded_media_meta) > 500:
            self._unlanded_media_meta.popitem(last=False)

    async def handle_media_fetch_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `[📥 让微信下载并回传]` button clicks on oversized/unlanded media notices."""
        raw_cb = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw_cb.startswith(MEDIA_FETCH_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        owner = self.store.owner
        if owner is not None and (sender_id is None or int(sender_id) != int(owner)):
            return {"status": "forbidden", "toast": "⛔ 仅主人账号可操作此下载按钮", "alert": True}

        action = raw_cb[len(MEDIA_FETCH_CALLBACK_PREFIX) :].strip()
        msg_key = (int(chat_id), int(msg_id))
        if action == "busy" or msg_key in self._media_fetch_inflight:
            return {"status": "busy", "toast": "⏳ 正在等待微信下载原文件，请稍候…"}

        entry = self.store.wx_entry_for_tg(int(chat_id), int(msg_id), side="bot") or self.store.wx_entry_for_tg(
            int(chat_id), int(msg_id), side="user"
        )
        if not entry:
            return {"status": "not_found", "toast": "⚠️ 找不到该媒体对应的微信消息记录", "alert": True}

        thread_id, msg_uid_opt, svr_id_opt = entry
        msg_uid = str(msg_uid_opt or "")
        svr_id = str(svr_id_opt or "")
        if not thread_id or (not msg_uid and not svr_id):
            return {"status": "not_found", "toast": "⚠️ 找不到该媒体的微信消息标识", "alert": True}

        meta = self._unlanded_media_meta.get(msg_key) or {}
        base_text = str(meta.get("base_text") or "")
        orig_fname = str(meta.get("filename") or "")
        msg_type = str(meta.get("msg_type") or "file")

        run_buttons = [[Button.inline("📥 让微信下载并回传", f"{MEDIA_FETCH_CALLBACK_PREFIX}run")]]
        busy_buttons = [[Button.inline("⏳ 微信下载中…", f"{MEDIA_FETCH_CALLBACK_PREFIX}busy")]]
        edit_fn = getattr(self.bot, "edit_message", None)

        self._media_fetch_inflight.add(msg_key)
        try:
            if callable(edit_fn) and base_text:
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, msg_id, base_text, buttons=busy_buttons, parse_mode="html")

            try:
                fetch_res = await self.wechat.fetch_media(
                    msg_uid or f"{thread_id}:0",
                    thread_id=thread_id,
                    svr_id=svr_id,
                    timeout=120.0,
                )
                effective_uid = str(fetch_res.get("msg_uid") or msg_uid)
                raw_bytes, _mime = await self.wechat.download_media(effective_uid, tier="full")
            except WeChatdError as exc:
                if callable(edit_fn) and base_text:
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, base_text, buttons=run_buttons, parse_mode="html")
                return {"status": "error", "error": exc.code, "toast": f"⚠️ {exc.message[:60]}", "alert": True}

            fname = str(fetch_res.get("filename") or orig_fname or f"{effective_uid.rsplit(':', 1)[-1]}.bin")
            if len(raw_bytes) > 10 * 1024 * 1024:
                file_arg = await upload_file_fast(self.bot, raw_bytes, file_name=fname)
            else:
                file_arg = io.BytesIO(raw_bytes)
                file_arg.name = fname

            send_kw: dict[str, Any] = {
                "reply_to": int(msg_id),
                "parse_mode": "html",
                "force_document": (msg_type == "file"),
            }
            if msg_type == "video":
                send_kw["supports_streaming"] = True

            sent = await self.bot.send_file(
                int(chat_id),
                file_arg,
                caption=f"📥 <code>{escape_html(fname)}</code>",
                **send_kw,
            )
            self._record_tg_msg(
                sent,
                tg_chat=int(chat_id),
                thread_id=thread_id,
                msg_uid=effective_uid,
                svr_id=svr_id,
                snippet_text=fname,
            )
            if callable(edit_fn):
                done_line = f"{base_text}\n✅ <b>原文件已下载并回传</b>".strip() if base_text else "✅ <b>原文件已下载并回传</b>"
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, msg_id, done_line, buttons=None, parse_mode="html")
            self._unlanded_media_meta.pop(msg_key, None)
            return {"status": "delivered", "filename": fname, "toast": "✅ 原文件已回传"}
        finally:
            self._media_fetch_inflight.discard(msg_key)

    # --- incoming friend verification requests (`friend_request.created`) -
    @staticmethod
    def _format_friend_request_html(rec: dict[str, Any], tok: str, *, status_line: str = "") -> str:
        nick = escape_html(str(rec.get("nickname") or rec.get("wxid") or "新朋友"))
        alias = str(rec.get("alias") or "").strip()
        wxid = str(rec.get("wxid") or "").strip()
        scene_lbl = escape_html(str(rec.get("scene_label") or "好友申请"))
        region = escape_html(str(rec.get("region") or "").strip())
        sign = escape_html(str(rec.get("signature") or "").strip())
        greeting = escape_html(str(rec.get("greeting") or "").strip())

        lines = [f"👋 <b>新的微信好友申请</b> · <b>{nick}</b>"]
        id_parts = []
        if alias:
            id_parts.append(f"微信号：<code>{escape_html(alias)}</code>")
        elif wxid and not wxid.startswith("v3_"):
            id_parts.append(f"ID：<code>{escape_html(wxid)}</code>")
        id_parts.append(f"来源：{scene_lbl}")
        if region:
            id_parts.append(f"地区：{region}")
        lines.append(" · ".join(id_parts))
        if sign:
            lines.append(f"签名：{sign}")
        if greeting:
            lines.append(f"<blockquote>💬 {greeting}</blockquote>")
        if status_line:
            lines.append(status_line)
        else:
            lines.append(f"<i>命令通过：</i><code>/accept {escape_html(tok)} [备注名]</code>")
        return "\n".join(lines)

    def _build_friend_req_buttons(self, tok: str) -> list[list[Any]]:
        return [
            [
                Button.inline("✅ 通过验证", f"{FRIEND_REQ_CALLBACK_PREFIX}ok:{tok}"),
                Button.inline("✏️ 通过并设备注", f"{FRIEND_REQ_CALLBACK_PREFIX}rmk:{tok}"),
            ]
        ]

    async def _handle_friend_request_created(self, data: dict[str, Any]) -> None:
        owner = self.store.owner
        if owner is None:
            return
        req_id = str(data.get("request_id") or "").strip()
        tok = req_id[3:13] if req_id.startswith("fr_") and len(req_id) >= 11 else secrets.token_hex(5)
        rec = {
            "tok": tok,
            "request_id": req_id,
            "wxid": str(data.get("wxid") or ""),
            "alias": str(data.get("alias") or ""),
            "nickname": str(data.get("nickname") or ""),
            "greeting": str(data.get("greeting") or ""),
            "scene_label": str(data.get("scene_label") or "好友申请"),
            "region": str(data.get("region") or ""),
            "signature": str(data.get("signature") or ""),
            "avatar_url": str(data.get("avatar_url") or ""),
            "accepted": False,
        }
        self.store.set(f"freq:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
        if req_id:
            self.store.set(f"freq_id:{req_id}", tok)

        html_text = self._format_friend_request_html(rec, tok)
        buttons = self._build_friend_req_buttons(tok)
        avatar_url = rec["avatar_url"]
        sent = None
        if avatar_url.startswith(("http://", "https://")):
            cover_hit = await fetch_link_cover_photo(avatar_url, http_client=self.link_http_client)
            if cover_hit is not None:
                av_bytes, av_name = cover_hit
                buf = io.BytesIO(av_bytes)
                buf.name = av_name
                sent = await self.bot.send_file(int(owner), buf, caption=html_text, buttons=buttons, parse_mode="html")
        if sent is None:
            sent = await self.bot.send_message(int(owner), html_text, buttons=buttons, parse_mode="html")
        sent_id = getattr(sent, "id", None)
        if sent_id is not None:
            rec["tg_msg_id"] = int(sent_id)
            self.store.set(f"freq:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))

    async def _execute_friend_accept(
        self,
        tok: str,
        rec: dict[str, Any],
        *,
        remark: str = "",
        chat_id: int,
        card_msg_id: int = 0,
    ) -> dict[str, Any]:
        if tok in self._friend_req_inflight:
            return {"status": "busy", "toast": "⏳ 正在微信中通过验证，请稍候…"}

        self._friend_req_inflight.add(tok)
        try:
            res = await self.wechat.accept_friend(
                request_id=str(rec.get("request_id") or ""),
                wxid=str(rec.get("wxid") or ""),
                nickname=str(rec.get("nickname") or ""),
                greeting=str(rec.get("greeting") or ""),
                remark=remark.strip(),
            )
            resolved_wxid = str(res.get("wxid") or rec.get("wxid") or "")
            final_remark = remark.strip() or str(res.get("remark") or "")
            rec["accepted"] = True
            if resolved_wxid:
                rec["wxid"] = resolved_wxid
            if final_remark:
                rec["remark"] = final_remark
            self.store.set(f"freq:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))

            rmk_note = f"（备注：<b>{escape_html(final_remark)}</b>）" if final_remark else ""
            status_html = f"✅ <b>已通过好友验证</b>{rmk_note}"
            updated_html = self._format_friend_request_html(rec, tok, status_line=status_html)

            open_btns: list[list[Any]] | None = None
            if resolved_wxid and not resolved_wxid.startswith("v3_"):
                cb_open = self.commands._register_ui_token({"action": "open", "wxid": resolved_wxid})
                open_btns = [[Button.inline("💬 创建并打开会话", cb_open)]]

            target_mid = card_msg_id or int(rec.get("tg_msg_id") or 0)
            edit_fn = getattr(self.bot, "edit_message", None)
            if callable(edit_fn) and target_mid > 0:
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, target_mid, updated_html, buttons=open_btns, parse_mode="html")
            return {"status": "accepted", "wxid": resolved_wxid, "remark": final_remark, "toast": "✅ 已通过好友验证"}
        except WeChatdError as exc:
            return {"status": "error", "error": exc.code, "message": exc.message, "toast": f"⚠️ {exc.message[:60]}", "alert": True}
        finally:
            self._friend_req_inflight.discard(tok)

    async def handle_friend_request_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `[✅ 通过验证]` and `[✏️ 通过并设备注]` button clicks (`wxfr:`)."""
        raw_cb = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw_cb.startswith(FRIEND_REQ_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        owner = self.store.owner
        if owner is not None and (sender_id is None or int(sender_id) != int(owner)):
            return {"status": "forbidden", "toast": "⛔ 无权操作好友验证面板", "alert": True}

        body = raw_cb[len(FRIEND_REQ_CALLBACK_PREFIX) :].strip()
        action, sep, tok = body.partition(":")
        if not sep or not tok:
            return {"status": "invalid", "toast": "⚠️ 无效的操作令牌"}

        raw_rec = self.store.get(f"freq:{tok}")
        if not raw_rec:
            return {"status": "expired", "toast": "⚠️ 该好友申请记录不存在或已过期", "alert": True}
        try:
            rec = json.loads(raw_rec)
        except ValueError:
            return {"status": "expired", "toast": "⚠️ 申请记录损坏", "alert": True}

        if rec.get("accepted"):
            return {"status": "already_accepted", "toast": "✅ 该好友申请已通过"}

        if action == "ok":
            self._pending_friend_remark.pop(int(sender_id or owner or 0), None)
            return await self._execute_friend_accept(tok, rec, remark="", chat_id=chat_id, card_msg_id=msg_id)

        if action == "rmk":
            uid = int(sender_id or owner or 0)
            self._pending_friend_remark[uid] = (tok, int(chat_id), int(msg_id))
            nick = escape_html(str(rec.get("nickname") or rec.get("wxid") or "新朋友"))
            await self.bot.send_message(
                chat_id,
                f"✏️ 请直接发送要为 <b>{nick}</b> 设置的微信备注名（发送 <code>/cancel</code> 取消）：",
                reply_to=msg_id,
                parse_mode="html",
            )
            return {"status": "awaiting_remark", "toast": "✏️ 请输入备注名"}

        return {"status": "unknown", "toast": ""}

    async def handle_private_friend_remark_input(
        self,
        *,
        sender_id: int | None,
        chat_id: int,
        text: str,
    ) -> bool:
        """Consume plain-text private reply when owner is prompted for a friend-accept remark."""
        if sender_id is None:
            return False
        pending = self._pending_friend_remark.get(int(sender_id))
        if pending is None:
            return False
        clean = (text or "").strip()
        if not clean:
            return False
        if clean.lower() in ("/cancel", "取消"):
            self._pending_friend_remark.pop(int(sender_id), None)
            await self.bot.send_message(chat_id, "已取消备注输入，你仍可随时点击原卡片按钮通过验证。")
            return True
        if clean.startswith("/"):
            return False

        self._pending_friend_remark.pop(int(sender_id), None)
        tok, card_chat, card_mid = pending
        raw_rec = self.store.get(f"freq:{tok}")
        if not raw_rec:
            await self.bot.send_message(chat_id, "⚠️ 该好友申请记录已过期。")
            return True
        rec = json.loads(raw_rec)
        res = await self._execute_friend_accept(tok, rec, remark=clean, chat_id=card_chat, card_msg_id=card_mid)
        if res.get("status") == "accepted":
            await self.bot.send_message(
                chat_id,
                f"✅ 已通过 <b>{escape_html(str(rec.get('nickname') or ''))}</b> 的好友验证，备注设为：<code>{escape_html(clean)}</code>",
                parse_mode="html",
            )
        else:
            await self.bot.send_message(
                chat_id,
                f"❌ 通过好友申请失败：<code>{escape_html(str(res.get('message') or res.get('toast') or '未知错误'))}</code>",
                parse_mode="html",
            )
        return True

    async def accept_friend_by_command(
        self,
        *,
        key: str,
        remark: str,
        chat_id: int,
    ) -> str:
        """Accept a friend request via `/accept <tok|request_id|wxid|nickname> [remark]`."""
        clean_key = (key or "").strip()
        if not clean_key:
            return "用法：<code>/accept 申请码 [备注名]</code>（也可以直接点击好友申请卡片上的按钮）"

        tok = clean_key
        if clean_key.startswith("fr_"):
            mapped_tok = self.store.get(f"freq_id:{clean_key}")
            if mapped_tok:
                tok = mapped_tok
        raw_rec = self.store.get(f"freq:{tok}")
        if raw_rec:
            rec = json.loads(raw_rec)
            res = await self._execute_friend_accept(tok, rec, remark=remark, chat_id=chat_id)
            if res.get("status") == "accepted":
                rmk_s = f"（备注：<code>{escape_html(remark)}</code>）" if remark else ""
                return f"✅ 已通过 <b>{escape_html(str(rec.get('nickname') or tok))}</b> 的好友验证{rmk_s}"
            return f"❌ 通过好友申请失败：<code>{escape_html(str(res.get('message') or res.get('toast') or '失败'))}</code>"

        # Fallback: direct wxid or nickname passed to `/accept`
        try:
            is_wxid = clean_key.startswith(("wxid_", "v3_"))
            res = await self.wechat.accept_friend(
                wxid=clean_key if is_wxid else "",
                nickname="" if is_wxid else clean_key,
                remark=remark.strip(),
            )
            rmk_s = f"（备注：<code>{escape_html(remark)}</code>）" if remark else ""
            return f"✅ 已通过 <b>{escape_html(str(res.get('nickname') or clean_key))}</b> 的好友验证{rmk_s}"
        except WeChatdError as exc:
            return f"❌ 通过好友申请失败：<code>{escape_html(exc.message)}</code>"

    # --- active WeChat Pat (`/pat` & `👋` Emoji Reaction) ------------------
    async def handle_pat_command(
        self,
        *,
        tg_chat: int,
        cmd_msg_id: int,
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        side: str = "user",
    ) -> dict[str, Any]:
        """Trigger WeChat native '拍一拍' on the replied message sender (or 1v1 peer)."""
        if cmd_msg_id > 0 and not self._claim_bounded_pair(self._handled_pat_cmds, tg_chat, cmd_msg_id):
            return {"status": "duplicate"}

        thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
        if not thread_id:
            noun = "话题" if tg_topic > 0 else "群"
            await self.bot.send_message(
                tg_chat,
                f"这个{noun}还没有绑定微信会话，发送 <code>/link</code> 绑定。",
                reply_to=cmd_msg_id if cmd_msg_id > 0 else None,
                parse_mode="html",
            )
            return {"status": "unlinked"}

        effective_reply = (
            int(reply_to_msg_id)
            if (reply_to_msg_id is not None and int(reply_to_msg_id) > 0 and int(reply_to_msg_id) != int(tg_topic))
            else None
        )
        wx_msg = ""
        wx_svr = ""
        if effective_reply:
            alt_side = "bot" if side == "user" else "user"
            entry = self.store.wx_entry_for_tg(tg_chat, effective_reply, side=side) or self.store.wx_entry_for_tg(
                tg_chat, effective_reply, side=alt_side
            )
            if not entry:
                await self._report_recall_issue(
                    tg_chat,
                    "找不到这条消息对应的微信记录，无法拍一拍",
                    reply_to=cmd_msg_id if cmd_msg_id > 0 else None,
                    topic=tg_topic,
                )
                return {"status": "not_mapped"}
            wx_msg = str(entry[1] or "")
            wx_svr = str(entry[2] or "")
        elif thread_id.endswith("@chatroom"):
            await self._report_recall_issue(
                tg_chat,
                "微信群聊内请先回复要拍一拍的那条群友消息，再发送 /pat",
                reply_to=cmd_msg_id if cmd_msg_id > 0 else None,
                topic=tg_topic,
            )
            return {"status": "reply_required"}

        self._recent_tg_pats[thread_id] = time.monotonic() + 10.0
        try:
            res = await self.wechat.pat_message(thread_id, msg_uid=wx_msg, svr_id=wx_svr)
        except WeChatdError as exc:
            self._recent_tg_pats.pop(thread_id, None)
            await self._report_recall_issue(
                tg_chat,
                exc.message,
                reply_to=cmd_msg_id if cmd_msg_id > 0 else None,
                topic=tg_topic,
            )
            return {"status": "failed", "error": exc.code, "message": exc.message}

        pat_svr = str(res.get("svr_id") or "")
        if pat_svr:
            self.store.add_sent(thread_id, pat_svr)

        if cmd_msg_id > 0:
            if self.user_ready and self.user is not None and hasattr(self.user, "delete_messages"):
                with contextlib.suppress(Exception):
                    await self.user.delete_messages(tg_chat, [cmd_msg_id])
            elif hasattr(self.bot, "delete_messages"):
                with contextlib.suppress(Exception):
                    await self.bot.delete_messages(tg_chat, [cmd_msg_id])

        pat_txt = str(res.get("text") or "").strip() or f"拍了拍 {self.contact_display_name(thread_id)}"
        kw: dict[str, Any] = {"silent": True, "parse_mode": "html"}
        if effective_reply:
            kw["reply_to"] = effective_reply
        elif tg_topic > 0:
            kw["reply_to"] = tg_topic
        await self.bot.send_message(tg_chat, format_pat(pat_txt), **kw)
        return {"status": "patted", "text": pat_txt}

    async def handle_tg_reaction(
        self,
        *,
        tg_chat: int,
        tg_msg_id: int,
        emoji: str,
        sender_id: int | None,
    ) -> dict[str, Any]:
        """Trigger WeChat native '拍一拍' when owner adds a `👋` Emoji Reaction to a bridged message."""
        if not self.config.pat_on_reaction or emoji != "👋":
            return {"status": "ignored"}
        owner = self.store.owner
        if owner is not None and (sender_id is None or int(sender_id) != int(owner)):
            return {"status": "forbidden"}
        if not self._claim_bounded_pair(self._handled_reaction_pats, tg_chat, tg_msg_id):
            return {"status": "duplicate"}

        entry = self.store.wx_entry_for_tg(tg_chat, tg_msg_id, side="bot") or self.store.wx_entry_for_tg(
            tg_chat, tg_msg_id, side="user"
        )
        if not entry:
            return {"status": "not_mapped"}
        thread_id, wx_msg_opt, wx_svr_opt = entry
        self._recent_tg_pats[thread_id] = time.monotonic() + 10.0
        try:
            res = await self.wechat.pat_message(
                thread_id,
                msg_uid=str(wx_msg_opt or ""),
                svr_id=str(wx_svr_opt or ""),
            )
            pat_svr = str(res.get("svr_id") or "")
            if pat_svr:
                self.store.add_sent(thread_id, pat_svr)
            return {"status": "patted", "text": str(res.get("text") or "")}
        except WeChatdError as exc:
            self._recent_tg_pats.pop(thread_id, None)
            return {"status": "failed", "error": exc.code, "message": exc.message}

    # --- Telegram MessageEdited -> atomic WeChat recall + resend ----------
    async def handle_tg_edit(
        self,
        *,
        tg_chat: int,
        tg_msg_id: int,
        new_text: str,
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        reply_sender_name: str = "",
        reply_text: str = "",
        side: str = "user",
        has_media: bool = False,
        is_forwarded: bool = False,
    ) -> dict[str, Any]:
        """Atomically recall an eligible self-sent WeChat text message and resend `new_text` on Telegram edit."""
        if not self.config.auto_replace_on_edit or is_forwarded or has_media:
            return {"status": "ignored"}
        raw = (new_text or "").strip()
        if not raw or raw.startswith("/") or raw.lstrip().startswith("//"):
            return {"status": "ignored"}

        thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
        if not thread_id:
            return {"status": "unlinked"}

        alt_side = "bot" if side == "user" else "user"
        entry = self.store.wx_entry_for_tg(tg_chat, tg_msg_id, side=side) or self.store.wx_entry_for_tg(
            tg_chat, tg_msg_id, side=alt_side
        )
        if not entry:
            return {"status": "not_mapped"}
        mapped_thread, wx_msg_opt, wx_svr_opt = entry
        if mapped_thread != thread_id:
            thread_id = mapped_thread
        wx_msg = str(wx_msg_opt or "")
        wx_svr = str(wx_svr_opt or "")
        if not wx_svr or not self.store.is_sent(thread_id, wx_svr):
            return {"status": "not_sender"}

        norm_new = self._normalize_outgoing_text(new_text)
        prev_snip = self._msg_snippets.get((int(tg_chat), int(tg_msg_id)))
        if prev_snip is not None and self._normalize_outgoing_text(prev_snip[1]) == norm_new:
            # Ignore spurious UpdateEditMessage triggered when Telegram attaches a link webpage preview!
            return {"status": "unchanged"}

        edit_key = (int(tg_chat), int(tg_msg_id), norm_new)
        if edit_key in self._handled_tg_edits:
            return {"status": "duplicate"}
        self._handled_tg_edits[edit_key] = None
        while len(self._handled_tg_edits) > 1000:
            self._handled_tg_edits.popitem(last=False)

        saved_ctx = self._outgoing_reply_ctx.get((int(tg_chat), int(tg_msg_id)))
        eff_reply_id = reply_to_msg_id if reply_to_msg_id is not None else (saved_ctx[0] if saved_ctx else None)
        eff_reply_sender = reply_sender_name or (saved_ctx[1] if saved_ctx else "")
        eff_reply_text = reply_text or (saved_ctx[2] if saved_ctx else "")

        quote_prefix = self._build_reply_quote_prefix(
            tg_chat,
            eff_reply_id,
            reply_sender_name=eff_reply_sender,
            reply_text=eff_reply_text,
        )
        r_uid, r_svr = self._resolve_reply_wx_target(tg_chat, thread_id, eff_reply_id)
        mentions = await self._extract_group_mentions(thread_id, norm_new)

        tag = (thread_id, wx_svr)
        if len(self._tg_recalls) > 500:
            self._tg_recalls.clear()
        self._tg_recalls.add(tag)
        self._recent_tg_recall_threads[thread_id] = time.monotonic() + 15.0
        inflight_ev = self._begin_inflight_send(thread_id)
        try:
            res = await self.wechat.replace_text(
                thread_id,
                norm_new,
                msg_uid=wx_msg,
                svr_id=wx_svr,
                quote_prefix=quote_prefix,
                reply_msg_uid=r_uid,
                reply_svr_id=r_svr,
                mentions=mentions,
            )
            new_svr = str(res.get("svr_id") or "")
            new_uid = str(res.get("msg_uid") or "")
            self._record_outgoing_wx_mapping(
                tg_chat=tg_chat,
                tg_msg_id=tg_msg_id,
                side=side,
                thread_id=thread_id,
                msg_uid=new_uid,
                svr_id=new_svr,
                text=new_text,
            )
            await self._send_recall_notice(
                tg_chat,
                thread_id,
                "已撤回原消息并重发修改内容",
                tg_topic=tg_topic,
                reply_to=tg_msg_id,
            )
            return {"status": "replaced", "svr_id": new_svr, "msg_uid": new_uid}
        except WeChatdError as exc:
            self._tg_recalls.discard(tag)
            self._recent_tg_recall_threads.pop(thread_id, None)
            if exc.code == "replace_not_text":
                return {"status": "ignored", "error": exc.code}
            if exc.code == "recall_window_expired":
                warn = "已超过微信 2 分钟撤回时限，编辑内容未同步到微信"
            else:
                warn = f"编辑撤回重发失败：{exc.message}"
            await self._report_recall_issue(tg_chat, warn, reply_to=tg_msg_id, topic=tg_topic)
            return {"status": "failed", "error": exc.code, "message": warn}
        finally:
            self._end_inflight_send(thread_id, inflight_ev)

    async def handle_telethon_edit_event(self, event: Any, *, via_bot: bool = False) -> dict[str, Any]:
        """Adapter converting Telethon `events.MessageEdited.Event` into `handle_tg_edit`."""
        msg = event.message
        tg_chat = int(event.chat_id)
        tg_msg_id = int(msg.id)
        await self._ensure_bot_identity()
        sender_id = getattr(msg, "sender_id", None) or getattr(event, "sender_id", None)
        if self._bot_id is not None and sender_id == self._bot_id:
            return {"status": "ignored"}
        if via_bot:
            owner = self.store.owner
            if owner is None or sender_id is None or int(sender_id) != int(owner):
                return {"status": "ignored"}

        is_forwarded = extract_tg_fwd_info(msg) is not None
        has_media = any(
            getattr(msg, attr, None) is not None
            for attr in ("photo", "video", "document", "voice", "sticker", "geo")
        )
        reply_hdr = getattr(msg, "reply_to", None)
        tg_topic = 0
        reply_to_msg_id: int | None = None
        if reply_hdr is not None:
            if getattr(reply_hdr, "forum_topic", False):
                tg_topic = int(
                    getattr(reply_hdr, "reply_to_top_id", None)
                    or getattr(reply_hdr, "reply_to_msg_id", 0)
                    or 0
                )
                raw_reply = getattr(reply_hdr, "reply_to_msg_id", None)
                if raw_reply and int(raw_reply) != tg_topic:
                    reply_to_msg_id = int(raw_reply)
            else:
                raw_reply = getattr(reply_hdr, "reply_to_msg_id", None)
                if raw_reply:
                    reply_to_msg_id = int(raw_reply)

        return await self.handle_tg_edit(
            tg_chat=tg_chat,
            tg_msg_id=tg_msg_id,
            new_text=str(getattr(msg, "raw_text", "") or ""),
            tg_topic=tg_topic,
            reply_to_msg_id=reply_to_msg_id,
            side="bot" if via_bot else "user",
            has_media=has_media,
            is_forwarded=is_forwarded,
        )

    @staticmethod
    def _sender_display_name(sender: Any) -> str:
        if sender is None:
            return ""
        first = str(getattr(sender, "first_name", "") or "").strip()
        last = str(getattr(sender, "last_name", "") or "").strip()
        full = " ".join(p for p in (first, last) if p).strip()
        if full:
            return full
        return str(getattr(sender, "title", "") or getattr(sender, "username", "") or "").strip()

    async def flush_tg_forwards(self, tg_chat: int, tg_topic: int = 0) -> dict[str, Any] | None:
        """Flush any buffered native Telegram forward batch for `(tg_chat, tg_topic)` immediately."""
        return await self.forwards.flush(tg_chat, tg_topic)

    async def handle_telethon_outgoing_event(self, event: Any, *, via_bot: bool = False) -> dict[str, Any] | None:
        """Adapter converting a real Telethon `events.NewMessage.Event` into `handle_tg_outgoing`."""
        msg = event.message
        tg_chat = int(event.chat_id)
        tg_msg_id = int(msg.id)

        # Detect Basic Group -> Supergroup migration service actions automatically
        action = getattr(msg, "action", None)
        if action is not None:
            mig_to = getattr(action, "channel_id", None)
            if isinstance(action, types.MessageActionChatMigrateTo) and mig_to:
                self.handle_chat_migration(tg_chat, int(f"-100{mig_to}"))
                return None
            mig_from = getattr(action, "chat_id", None)
            if isinstance(action, types.MessageActionChannelMigrateFrom) and mig_from:
                self.handle_chat_migration(-abs(int(mig_from)), tg_chat)
                return None
            return None

        # Ignore bot-originated messages to avoid loops
        await self._ensure_bot_identity()
        sender_id = getattr(msg, "sender_id", None)
        if sender_id is None:
            sender_id = getattr(event, "sender_id", None)
        if self._bot_id is not None and sender_id == self._bot_id:
            return None

        # When received via bot listener (e.g. topics/oaforum without logged-in user session),
        # only forward messages sent by the configured owner.
        if via_bot:
            owner = self.store.owner
            if owner is None or sender_id is None or int(sender_id) != int(owner):
                return None

        fwd_info = extract_tg_fwd_info(msg)
        text = str(getattr(msg, "raw_text", "") or "")
        # Ignore slash commands AND `//` internal Telegram-only notes ONLY on non-forwarded messages!
        if fwd_info is None and (text.startswith("/") or text.lstrip().startswith("//")):
            return None

        # Deduplicate across `user` and `bot` listeners in supergroups so each message forwards at most once.
        if not self._claim_tg_msg(tg_chat, tg_msg_id):
            return None

        reply_to_hdr = getattr(msg, "reply_to", None)
        tg_topic = 0
        reply_to_msg_id: int | None = None
        if reply_to_hdr is not None:
            if getattr(reply_to_hdr, "forum_topic", False):
                tg_topic = int(
                    getattr(reply_to_hdr, "reply_to_top_id", None)
                    or getattr(reply_to_hdr, "reply_to_msg_id", 0)
                    or 0
                )
                raw_reply = getattr(reply_to_hdr, "reply_to_msg_id", None)
                if raw_reply and int(raw_reply) != tg_topic:
                    reply_to_msg_id = int(raw_reply)
            else:
                raw_reply = getattr(reply_to_hdr, "reply_to_msg_id", None)
                if raw_reply:
                    reply_to_msg_id = int(raw_reply)

        downloader = self.bot if via_bot else (self.user or self.bot)
        side = "bot" if via_bot else "user"

        if fwd_info is not None:
            if (int(tg_chat), int(tg_topic)) in self._tg_out_albums or (int(tg_chat), int(tg_topic)) in self._tg_out_album_inflight:
                await self.flush_tg_outgoing_album(tg_chat, tg_topic)
            thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
            if not thread_id:
                return None

            f_kind: str | None = None
            f_fname = ""
            f_mime = ""
            f_voice_dur = 0.0
            f_loc: tuple[float, float, str] | tuple[float, float, str, str] | None = None
            f_dl: Callable[[], Awaitable[bytes]] | None = None

            if getattr(msg, "geo", None) is not None:
                f_kind = "location"
                geo = msg.geo
                venue_obj = getattr(msg, "venue", None)
                v_title = str(getattr(venue_obj, "title", "") or "")
                v_addr = str(getattr(venue_obj, "address", "") or "")
                f_loc = (float(geo.lat), float(geo.long), v_title, v_addr)
            elif getattr(msg, "voice", None) is not None:
                f_kind = "voice"
                for attr in getattr(getattr(msg, "document", None), "attributes", []) or []:
                    if isinstance(attr, types.DocumentAttributeAudio):
                        f_voice_dur = float(getattr(attr, "duration", 0) or 0)

                async def _dl_v() -> bytes:
                    return bytes(await download_file_fast(downloader, msg))

                f_dl = _dl_v
            elif getattr(msg, "sticker", None) is not None:
                f_kind = "sticker"
                f_mime = str(getattr(getattr(msg, "file", None), "mime_type", "image/webp") or "image/webp")

                async def _dl_s() -> bytes:
                    return bytes(await download_file_fast(downloader, msg))

                f_dl = _dl_s
            elif getattr(msg, "photo", None) is not None:
                f_kind = "photo"
                f_fname = "photo.jpg"

                async def _dl_p() -> bytes:
                    return bytes(await download_file_fast(downloader, msg))

                f_dl = _dl_p
            elif getattr(msg, "video", None) is not None:
                f_kind = "video"
                f_fname = str(getattr(getattr(msg, "file", None), "name", "") or "video.mp4")

                async def _dl_vid() -> bytes:
                    return bytes(await download_file_fast(downloader, msg))

                f_dl = _dl_vid
            elif getattr(msg, "document", None) is not None:
                f_kind = "document"
                f_fname = str(getattr(getattr(msg, "file", None), "name", "") or "file.bin")
                f_mime = str(getattr(getattr(msg, "file", None), "mime_type", "") or "")

                async def _dl_doc() -> bytes:
                    return bytes(await download_file_fast(downloader, msg))

                f_dl = _dl_doc

            return await self.forwards.enqueue(
                thread_id=thread_id,
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                entry=ForwardEntry(
                    tg_msg_id=tg_msg_id,
                    side=side,
                    msg=msg,
                    fwd_info=fwd_info,
                    raw_text=text,
                    tg_media_kind=f_kind,
                    tg_media_filename=f_fname,
                    tg_media_mime=f_mime,
                    tg_voice_duration=f_voice_dur,
                    tg_location=f_loc,
                    download_fn=f_dl,
                ),
            )

        reply_sender = ""
        reply_text = ""
        if reply_to_msg_id:
            with contextlib.suppress(Exception):
                replied = await event.get_reply_message()
                if replied:
                    reply_text = str(getattr(replied, "raw_text", "") or "")
                    sender_obj = getattr(replied, "sender", None)
                    if sender_obj is None and callable(getattr(replied, "get_sender", None)):
                        with contextlib.suppress(Exception):
                            sender_obj = await replied.get_sender()
                    reply_sender = self._sender_display_name(sender_obj)

        media_kind: str | None = None
        media_bytes: bytes | None = None
        media_filename = ""
        media_mime = ""
        voice_duration = 0.0
        location: tuple[float, float, str] | tuple[float, float, str, str] | None = None

        raw_gid = getattr(msg, "grouped_id", None)
        gid_clean = str(raw_gid).strip() if raw_gid is not None else ""

        # Fast-path for grouped album media: register into album buffer BEFORE awaiting large downloads
        # so mixed large-video + small-photo albums never split or reorder during download!
        if gid_clean and self.config.tg_album_window_sec > 0:
            alb_kind: str | None = None
            alb_fname = ""
            alb_mime = ""
            if getattr(msg, "photo", None) is not None:
                alb_kind = "photo"
                alb_fname = "photo.jpg"
            elif getattr(msg, "video", None) is not None:
                alb_kind = "video"
                alb_fname = str(getattr(msg.file, "name", "") or "video.mp4")
            elif getattr(msg, "document", None) is not None and getattr(msg, "voice", None) is None and getattr(msg, "sticker", None) is None:
                alb_kind = "document"
                alb_fname = str(getattr(msg.file, "name", "") or "file.bin")
                alb_mime = str(getattr(msg.file, "mime_type", "") or "")

            if alb_kind is not None:
                thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
                if not thread_id:
                    return None

                async def _lazy_dl() -> bytes:
                    return bytes(await download_file_fast(downloader, msg))

                await self._enqueue_tg_outgoing_album_item(
                    grouped_id=gid_clean,
                    thread_id=thread_id,
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    entry=_TgOutAlbumEntry(
                        tg_msg_id=tg_msg_id,
                        side="bot" if via_bot else "user",
                        media_kind=alb_kind,
                        download_fn=_lazy_dl,
                        media_filename=alb_fname,
                        media_mime=alb_mime,
                        text=text,
                        reply_to_msg_id=reply_to_msg_id,
                        reply_sender_name=reply_sender,
                        reply_text=reply_text,
                    ),
                )
                return {"status": "buffered_album", "grouped_id": gid_clean}

        if getattr(msg, "geo", None) is not None:
            media_kind = "location"
            geo = msg.geo
            venue_obj = getattr(msg, "venue", None)
            venue_title = str(getattr(venue_obj, "title", "") or "")
            venue_addr = str(getattr(venue_obj, "address", "") or "")
            location = (float(geo.lat), float(geo.long), venue_title, venue_addr)
        elif getattr(msg, "voice", None) is not None:
            media_kind = "voice"
            media_bytes = bytes(await download_file_fast(downloader, msg))
            for attr in getattr(msg.document, "attributes", []):
                if isinstance(attr, types.DocumentAttributeAudio):
                    voice_duration = float(getattr(attr, "duration", 0) or 0)
        elif getattr(msg, "sticker", None) is not None:
            media_kind = "sticker"
            media_mime = str(getattr(msg.file, "mime_type", "image/webp") or "image/webp")
            media_bytes = bytes(await download_file_fast(downloader, msg))
        elif getattr(msg, "photo", None) is not None:
            media_kind = "photo"
            media_filename = "photo.jpg"
            media_bytes = bytes(await download_file_fast(downloader, msg))
        elif getattr(msg, "video", None) is not None:
            media_kind = "video"
            media_filename = str(getattr(msg.file, "name", "") or "video.mp4")
            media_bytes = bytes(await download_file_fast(downloader, msg))
        elif getattr(msg, "document", None) is not None:
            media_kind = "document"
            media_filename = str(getattr(msg.file, "name", "") or "file.bin")
            media_mime = str(getattr(msg.file, "mime_type", "") or "")
            media_bytes = bytes(await download_file_fast(downloader, msg))

        out_res = await self.handle_tg_outgoing(
            tg_chat=tg_chat,
            tg_msg_id=tg_msg_id,
            text=text,
            tg_topic=tg_topic,
            reply_to_msg_id=reply_to_msg_id,
            reply_sender_name=reply_sender,
            reply_text=reply_text,
            media_kind=media_kind,
            media_bytes=media_bytes,
            media_filename=media_filename,
            media_mime=media_mime,
            voice_duration=voice_duration,
            location=location,
            side=side,
        )
        if out_res and out_res.get("thread_id"):
            tg_date = extract_tg_msg_date(msg)
            media_uid = extract_tg_media_uid(msg)
            text_hash = self.store.normalize_fwd_text_hash(text)
            if tg_date > 0 and (media_uid or text_hash):
                self.store.index_tg_forward(
                    tg_chat,
                    side,
                    tg_msg_id,
                    tg_date=tg_date,
                    sender_kind="user",
                    media_uid=media_uid,
                    text_hash=text_hash,
                    wx_thread=str(out_res["thread_id"]),
                    wx_msg=str(out_res.get("msg_uid") or "") or None,
                    wx_server=str(out_res.get("svr_id") or "") or None,
                )
        return out_res

    # --- durable tg_outbox worker -----------------------------------------
    async def process_outbox_once(self, *, now: float | None = None, limit: int = 16) -> int:
        """Process one batch of due `tg_outbox` head rows. Returns count of successfully delivered items."""
        ts = float(time.time()) if now is None else float(now)
        self.store.prune_outbox(
            ts,
            max_age_seconds=self.config.outbox_max_age_sec,
            max_items=self.config.outbox_max_items,
        )
        due = self.store.outbox_due_heads(now=ts, limit=limit)
        delivered = 0
        for row in due:
            row_id = int(row["id"])
            attempts = int(row["attempts"])
            payload = row["payload"]
            try:
                await self.handle_event(payload, from_outbox=True)
                self.store.outbox_complete(row_id)
                delivered += 1
            except _TRANSIENT_ERRORS as exc:
                if self.config.outbox_max_retries > 0 and (attempts + 1) >= self.config.outbox_max_retries:
                    log.warning("Outbox row %s reached max_retries=%d; dropping", row_id, self.config.outbox_max_retries)
                    self.store.outbox_complete(row_id)
                    continue
                base = max(0.5, float(self.config.outbox_base_backoff_sec))
                max_b = max(base, float(self.config.outbox_max_backoff_sec))
                backoff = min(max_b, base * (2.0 ** min(attempts, 8)))
                if isinstance(exc, FloodWaitError):
                    backoff = max(backoff, float(exc.seconds) + 1.0)
                self.store.outbox_reschedule(
                    row_id,
                    next_retry_at=ts + backoff,
                    last_error=str(exc),
                )
            except Exception as exc:
                log.exception("Permanent failure processing outbox row %s; dropping", row_id)
                self.store.outbox_complete(row_id)
                _ = exc
        return delivered

    async def run_outbox_loop(self) -> None:
        poll_cap = max(0.5, float(self.config.outbox_poll_interval_sec))
        while not self._stop_event.is_set():
            try:
                await self.process_outbox_once()
            except Exception:
                log.exception("Outbox worker iteration failed")
            next_at = self.store.outbox_next_retry_at()
            wait = poll_cap if next_at is None else max(0.5, min(poll_cap, next_at - time.time()))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait)

    # --- SSE event consumption loop ---------------------------------------
    async def run_sse_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            cursor = self.store.get_wechatd_cursor()
            try:
                async for ev in self.wechat.iter_events(after=cursor):
                    if self._stop_event.is_set():
                        break
                    backoff = 1.0
                    await self.handle_event(ev)
                    ev_id = ev.get("id")
                    if isinstance(ev_id, int) and ev_id > cursor:
                        cursor = ev_id
                        self.store.set_wechatd_cursor(cursor)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("wechatd SSE stream disconnected (%s); reconnecting in %.1fs", exc, backoff)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                backoff = min(30.0, backoff * 2.0)

    async def stop(self) -> None:
        self._stop_event.set()
        await self.tg_login.stop()
        await self.relay_login.stop()
        await self.wx_login.stop()
        await self.calls.stop()
        for tid in list(self._album_buffers):
            with contextlib.suppress(Exception):
                await self.flush_album(tid)
        for out_chat, out_topic in list(self._tg_out_albums):
            with contextlib.suppress(Exception):
                await self.flush_tg_outgoing_album(out_chat, out_topic)
        for fwd_chat, fwd_topic in self.forwards.pending_keys():
            with contextlib.suppress(Exception):
                await self.flush_tg_forwards(fwd_chat, fwd_topic)
        for task in list(self._notice_tasks) + list(self._bg_tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._notice_tasks.clear()
        self._bg_tasks.clear()
        await self.reader.stop()
        await self.geocoder.close()
        await self.social.close()
        await self.sticker_packs.close()

    async def format_outgoing_location(
        self,
        location: tuple[float, float, str] | tuple[float, float, str, str],
    ) -> str:
        """Resolve reverse-geocoded POI/address for plain coordinate pins and format WeChat location text."""
        lat = float(location[0])
        lng = float(location[1])
        title = str(location[2] or "").strip() if len(location) >= 3 else ""
        address = str(location[3] or "").strip() if len(location) >= 4 else ""

        if not title and not address and self.config.location_reverse_geocode:
            resolved = await self.geocoder.resolve(
                lat,
                lng,
                coord_system=self.config.location_coord_system,
            )
            if resolved is not None:
                title, address = resolved

        return format_outgoing_location_text(
            lat,
            lng,
            title=title,
            address=address,
            coord_system=self.config.location_coord_system,
            include_map_link=self.config.location_map_link,
        )
