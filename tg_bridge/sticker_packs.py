"""Telegram Sticker Pack manager for WeChat stickers (`sticker_pack_auto` + `/addsticker`)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
from typing import Any

import httpx

from .emojis import extract_emoji_list, is_emoji_token
from .media import (
    MediaConversionError,
    animated_to_webm_sticker,
    normalize_static_sticker_webp,
    probe_sticker_image,
    sniff_sticker_format,
    wxgf_to_sticker,
)
from .store import Store

log = logging.getLogger(__name__)

OFFICIAL_BOT_API_URL = "https://api.telegram.org"
AUTO_ALIAS = "__auto__"
DEFAULT_MANUAL_ALIAS = "__default__"
STICKER_PACK_MAX_ITEMS = 120
_MAX_OCCUPIED_RETRIES = 3

_FMT_FILE_INFO: dict[str, tuple[str, str]] = {
    "static": ("sticker.webp", "image/webp"),
    "video": ("sticker.webm", "video/webm"),
    "animated": ("sticker.tgs", "application/x-tgsticker"),
}


class StickerPackError(RuntimeError):
    """Raised when Telegram Bot API rejects a sticker pack operation."""

    def __init__(self, message: str, *, status_code: int = 400, retry_after: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def normalize_manual_alias(raw: str | None) -> str:
    """Normalize a manual sticker pack alias; rejects reserved auto-collect aliases."""
    cleaned = " ".join((raw or "").strip().split())
    low = cleaned.lower()
    if not cleaned or low in ("default", "默认", "__default__"):
        return DEFAULT_MANUAL_ALIAS
    if low in ("auto", "自动", "__auto__"):
        raise ValueError("reserved_auto_alias")
    if all(ord(ch) < 128 for ch in cleaned):
        return low
    return cleaned


def parse_addsticker_args(raw: str | None) -> tuple[str | None, str | None]:
    """Parse `/addsticker [alias] [emoji]` into `(alias, emoji)`."""
    text = (raw or "").strip()
    if not text:
        return None, None
    parts = text.split()
    if len(parts) == 1:
        tok = parts[0]
        if is_emoji_token(tok):
            return None, tok
        return tok, None
    if is_emoji_token(parts[-1]):
        alias = " ".join(parts[:-1]).strip() or None
        return alias, parts[-1]
    return " ".join(parts).strip() or None, None


def _sanitize_bot_username(bot_username: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "", (bot_username or "").strip()).lower()
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "bot"


def _clean_short_stem(stem: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", stem).lower()
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"wx_{cleaned}" if cleaned else "wx"
    return cleaned


def build_sticker_set_short_name(
    kind: str,
    alias: str,
    volume: int,
    bot_username: str,
    *,
    nonce: str = "",
) -> str:
    """Build a Telegram-valid sticker set `short_name` (`<= 64` chars, ending with `_by_<bot>`)."""
    bot = _sanitize_bot_username(bot_username)
    suffix = f"_by_{bot}"
    vol = max(1, int(volume))
    nonce_part = re.sub(r"[^a-z0-9]", "", (nonce or "").lower())[:6]
    tail = f"_{nonce_part}" if nonce_part else ""
    max_stem = max(4, 64 - len(suffix) - len(tail))

    if kind == "auto" or alias == AUTO_ALIAS:
        stem = f"wx_auto_{vol}"
    elif alias == DEFAULT_MANUAL_ALIAS:
        stem = f"wx_fav_{vol}"
    else:
        raw_alias = (alias or "").strip()
        is_ascii = all(ord(ch) < 128 for ch in raw_alias)
        ascii_slug = re.sub(r"[^a-z0-9]+", "_", raw_alias.lower()).strip("_") if is_ascii else ""
        vol_tag = f"_{vol}" if vol > 1 else ""
        alias_hash = hashlib.sha256(raw_alias.encode("utf-8")).hexdigest()[:10]
        if ascii_slug:
            candidate = f"wx_p_{ascii_slug}{vol_tag}"
            if len(candidate) <= max_stem:
                stem = candidate
            else:
                keep = max(1, max_stem - len("wx_p_") - len(vol_tag) - 7)
                stem = f"wx_p_{ascii_slug[:keep].rstrip('_')}_{alias_hash[:6]}{vol_tag}"
        else:
            stem = f"wx_p_{alias_hash}{vol_tag}"

    stem = _clean_short_stem(stem)
    if len(stem) > max_stem:
        vol_tag = f"_{vol}" if vol > 1 else ""
        h6 = hashlib.sha256(f"{kind}:{alias}:{vol}".encode()).hexdigest()[:6]
        keep = max(2, max_stem - len(vol_tag) - len(h6) - 1)
        stem = _clean_short_stem(f"{stem[:keep].rstrip('_')}_{h6}{vol_tag}")[:max_stem].rstrip("_")
    return f"{stem}{tail}{suffix}"


def build_sticker_set_title(
    kind: str,
    alias: str,
    volume: int,
    *,
    prefix: str = "微信表情",
) -> str:
    """Build a Telegram-valid sticker set display title (`1..64` chars)."""
    vol = max(1, int(volume))
    pfx = (prefix or "微信表情").strip() or "微信表情"
    if kind == "auto" or alias == AUTO_ALIAS:
        base = pfx
        vol_suffix = f" #{vol}"
    elif alias == DEFAULT_MANUAL_ALIAS:
        base = f"{pfx}收藏"
        vol_suffix = f" #{vol}" if vol > 1 else ""
    else:
        base = (alias or "").strip() or f"{pfx}收藏"
        vol_suffix = f" #{vol}" if vol > 1 else ""
    max_base = max(1, 64 - len(vol_suffix))
    return f"{base[:max_base].rstrip()}{vol_suffix}"


def pack_url(short_name: str) -> str:
    return f"https://t.me/addstickers/{short_name}"


def _is_occupied_error(msg: str) -> bool:
    low = msg.lower()
    return "stickerset_name_occupied" in low or "name is already occupied" in low


def _is_too_much_error(msg: str) -> bool:
    low = msg.lower()
    return "stickers_too_much" in low or "too many stickers" in low


def _is_set_invalid_error(msg: str) -> bool:
    low = msg.lower()
    return "stickerset_invalid" in low or "sticker set is invalid" in low


async def prepare_sticker_upload(
    raw_bytes: bytes,
    mime: str = "",
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[bytes, str, str, str]:
    """Convert raw sticker/image bytes into `(payload, filename, mime, format)`.

    `format` is one of `'static'`, `'video'`, or `'animated'`.
    """
    if not raw_bytes:
        raise MediaConversionError("Empty sticker payload")

    mime_l = (mime or "").lower()
    # 1. Lottie .tgs (gzipped JSON <= 64 KiB)
    if ("tgsticker" in mime_l or mime_l.endswith("tgs")) and raw_bytes[:2] == b"\x1f\x8b" and len(raw_bytes) <= 64 * 1024:
        fname, out_mime = _FMT_FILE_INFO["animated"]
        return raw_bytes, fname, out_mime, "animated"

    fmt = sniff_sticker_format(raw_bytes)

    # 2. Already WebM video sticker (<= 256 KiB)
    if fmt == "webm" and len(raw_bytes) <= 256 * 1024:
        fname, out_mime = _FMT_FILE_INFO["video"]
        return raw_bytes, fname, out_mime, "video"

    # 3. WeChat WXGF container -> VP9 WebM video sticker or static 512px WebP
    if fmt == "wxgf":
        wxgf_payload = raw_bytes[1:] if (len(raw_bytes) >= 9 and raw_bytes[1:5] == b"wxgf") else raw_bytes
        wxgf_bytes, out_mime = await wxgf_to_sticker(wxgf_payload, ffmpeg_bin=ffmpeg_bin)
        if out_mime == "video/webm":
            fname, vmime = _FMT_FILE_INFO["video"]
            return wxgf_bytes, fname, vmime, "video"
        fname, smime = _FMT_FILE_INFO["static"]
        return wxgf_bytes, fname, smime, "static"

    # 4. Animated GIF or multi-frame animated WebP -> VP9 WebM video sticker
    if fmt in ("gif", "webp"):
        img_info = await asyncio.to_thread(probe_sticker_image, raw_bytes)
        if img_info is None:
            raise MediaConversionError(f"Invalid or undecodable {fmt.upper()} sticker payload")
        if img_info[3] > 1:
            webm_bytes, out_mime = await animated_to_webm_sticker(raw_bytes, ffmpeg_bin=ffmpeg_bin)
            if out_mime == "video/webm":
                fname, vmime = _FMT_FILE_INFO["video"]
                return webm_bytes, fname, vmime, "video"

    # 5. Static image (WebP / PNG / JPEG / 1-frame GIF / fallback GIF frame) -> 512px RGBA WebP <= 512 KiB
    webp_bytes = await asyncio.to_thread(normalize_static_sticker_webp, raw_bytes)
    fname, smime = _FMT_FILE_INFO["static"]
    return webp_bytes, fname, smime, "static"


class StickerPackManager:
    """Manages Telegram Sticker Pack creation, deduplication, 120-item rollover, and Bot API calls."""

    def __init__(
        self,
        store: Store,
        *,
        bot_token: str,
        proxy: str = "",
        api_url: str = OFFICIAL_BOT_API_URL,
        ffmpeg_bin: str = "ffmpeg",
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_items_per_pack: int = STICKER_PACK_MAX_ITEMS,
    ) -> None:
        self.store = store
        self._token = (bot_token or "").strip()
        self._proxy = (proxy or "").strip()
        self._base_url = (api_url or OFFICIAL_BOT_API_URL).strip().rstrip("/")
        self._ffmpeg_bin = ffmpeg_bin
        self._external_http = http_client is not None
        self._http = http_client
        self._transport = transport
        self.max_items_per_pack = max(1, int(max_items_per_pack))
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._lock_refs: dict[tuple[str, str], int] = {}

    def _acquire_lock_entry(self, kind: str, alias: str) -> tuple[tuple[str, str], asyncio.Lock]:
        key = (kind, alias)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        self._lock_refs[key] = self._lock_refs.get(key, 0) + 1
        return key, lock

    def _release_lock_entry(self, key: tuple[str, str], lock: asyncio.Lock) -> None:
        rem = self._lock_refs.get(key, 1) - 1
        if rem <= 0:
            self._lock_refs.pop(key, None)
            if self._locks.get(key) is lock and not lock.locked():
                self._locks.pop(key, None)
        else:
            self._lock_refs[key] = rem

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            kw: dict[str, Any] = {"timeout": httpx.Timeout(60.0, connect=15.0)}
            if self._transport is not None:
                kw["transport"] = self._transport
            elif self._proxy:
                kw["proxy"] = self._proxy
            self._http = httpx.AsyncClient(**kw)
        return self._http

    async def close(self) -> None:
        if self._http is not None and not self._external_http:
            client, self._http = self._http, None
            await client.aclose()

    async def _api(
        self,
        method: str,
        *,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> Any:
        if not self._token:
            raise StickerPackError("Missing TG_BOT_TOKEN for StickerPackManager")
        http = self._ensure_http()
        url = f"{self._base_url}/bot{self._token}/{method}"
        if files is not None:
            encoded_data = {
                k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))
                for k, v in (data or {}).items()
                if v is not None
            }
            resp = await http.post(url, data=encoded_data, files=files)
        else:
            resp = await http.post(url, json={k: v for k, v in (json_body or {}).items() if v is not None})

        try:
            payload = resp.json()
        except ValueError as exc:
            raise StickerPackError(f"Invalid Bot API JSON ({resp.status_code})", status_code=resp.status_code) from exc

        if isinstance(payload, dict) and payload.get("ok") is True:
            return payload.get("result")

        code = int(payload.get("error_code") or resp.status_code or 400) if isinstance(payload, dict) else resp.status_code
        desc = str(payload.get("description") or "Bot API error") if isinstance(payload, dict) else "Bot API error"
        params = payload.get("parameters") if isinstance(payload, dict) else None
        retry_after = int(params.get("retry_after") or 0) if isinstance(params, dict) else 0
        raise StickerPackError(desc, status_code=code, retry_after=retry_after)

    async def _fetch_latest_file_ids(self, short_name: str) -> tuple[str, str]:
        try:
            res = await self._api("getStickerSet", json_body={"name": short_name})
            stickers = res.get("stickers") if isinstance(res, dict) else None
            if isinstance(stickers, list) and stickers:
                last = stickers[-1]
                if isinstance(last, dict):
                    return str(last.get("file_id") or ""), str(last.get("file_unique_id") or "")
        except Exception:
            log.debug("Could not fetch getStickerSet metadata for %s", short_name, exc_info=True)
        return "", ""

    async def collect_sticker(
        self,
        *,
        owner_id: int,
        bot_username: str,
        raw_bytes: bytes,
        mime: str = "",
        kind: str = "manual",
        alias: str | None = None,
        emoji: str | None = None,
        title_prefix: str = "微信表情",
        default_emoji: str = "😊",
        is_auto: bool = False,
    ) -> dict[str, Any]:
        """Add a sticker to an existing or newly created Telegram Sticker Pack."""
        norm_kind = "auto" if (is_auto or kind == "auto") else "manual"
        norm_alias = AUTO_ALIAS if norm_kind == "auto" else normalize_manual_alias(alias)
        emoji_list = extract_emoji_list(emoji, fallback=default_emoji)
        primary_emoji = emoji_list[0]
        content_hash = hashlib.sha256(raw_bytes).hexdigest()[:32]

        lock_key, lock = self._acquire_lock_entry(norm_kind, norm_alias)
        try:
            async with lock:
                dup = self.store.find_sticker_item_in_alias(norm_kind, norm_alias, content_hash)
                if dup is not None:
                    return {
                        "status": "duplicate",
                        "short_name": dup["short_name"],
                        "title": dup["title"],
                        "url": pack_url(dup["short_name"]),
                        "volume": dup["volume"],
                        "count": dup["count"],
                        "emoji": dup["emoji"],
                    }

                payload, fname, out_mime, fmt = await prepare_sticker_upload(
                    raw_bytes,
                    mime,
                    ffmpeg_bin=self._ffmpeg_bin,
                )

                # Try adding to active non-full pack first
                pack = self.store.get_active_sticker_pack(
                    norm_kind, norm_alias, max_items=self.max_items_per_pack,
                )
                if pack is not None:
                    short_name = pack["short_name"]
                    try:
                        input_sticker = {
                            "sticker": "attach://sticker_0",
                            "format": fmt,
                            "emoji_list": emoji_list,
                        }
                        await self._api(
                            "addStickerToSet",
                            data={
                                "user_id": int(owner_id),
                                "name": short_name,
                                "sticker": input_sticker,
                            },
                            files={"sticker_0": (fname, payload, out_mime)},
                        )
                        file_id, file_uid = await self._fetch_latest_file_ids(short_name)
                        new_count = self.store.add_sticker_pack_item(
                            short_name,
                            content_hash,
                            file_id=file_id or content_hash,
                            file_unique_id=file_uid,
                            sticker_format=fmt,
                            emoji=primary_emoji,
                            max_items=self.max_items_per_pack,
                        )
                        return {
                            "status": "added",
                            "short_name": short_name,
                            "title": pack["title"],
                            "url": pack_url(short_name),
                            "volume": pack["volume"],
                            "count": new_count,
                            "emoji": primary_emoji,
                        }
                    except StickerPackError as exc:
                        if is_auto and (exc.status_code == 429 or exc.retry_after > 0):
                            log.debug("Skipping auto-collect sticker due to FloodWait (%ss)", exc.retry_after)
                            return {"status": "skipped", "reason": "flood_wait"}
                        err_text = str(exc)
                        if _is_too_much_error(err_text):
                            self.store.mark_sticker_pack_full(short_name, count=self.max_items_per_pack)
                            pack = None
                        elif _is_set_invalid_error(err_text):
                            self.store.delete_sticker_pack(short_name)
                            pack = None
                        else:
                            raise

                # Create a new pack volume
                volume = self.store.next_sticker_pack_volume(norm_kind, norm_alias)
                title = build_sticker_set_title(norm_kind, norm_alias, volume, prefix=title_prefix)
                nonce = ""
                for attempt in range(_MAX_OCCUPIED_RETRIES + 1):
                    short_name = build_sticker_set_short_name(
                        norm_kind, norm_alias, volume, bot_username, nonce=nonce,
                    )
                    input_sticker = {
                        "sticker": "attach://sticker_0",
                        "format": fmt,
                        "emoji_list": emoji_list,
                    }
                    try:
                        await self._api(
                            "createNewStickerSet",
                            data={
                                "user_id": int(owner_id),
                                "name": short_name,
                                "title": title,
                                "stickers": [input_sticker],
                            },
                            files={"sticker_0": (fname, payload, out_mime)},
                        )
                        break
                    except StickerPackError as exc:
                        if is_auto and (exc.status_code == 429 or exc.retry_after > 0):
                            log.debug("Skipping auto-collect pack create due to FloodWait (%ss)", exc.retry_after)
                            return {"status": "skipped", "reason": "flood_wait"}
                        if _is_occupied_error(str(exc)) and attempt < _MAX_OCCUPIED_RETRIES:
                            nonce = secrets.token_hex(2)
                            continue
                        raise

                self.store.upsert_sticker_pack(
                    short_name,
                    kind=norm_kind,
                    alias=norm_alias,
                    volume=volume,
                    title=title,
                    count=0,
                    is_full=False,
                )
                file_id, file_uid = await self._fetch_latest_file_ids(short_name)
                new_count = self.store.add_sticker_pack_item(
                    short_name,
                    content_hash,
                    file_id=file_id or content_hash,
                    file_unique_id=file_uid,
                    sticker_format=fmt,
                    emoji=primary_emoji,
                    max_items=self.max_items_per_pack,
                )
                return {
                    "status": "added",
                    "short_name": short_name,
                    "title": title,
                    "url": pack_url(short_name),
                    "volume": volume,
                    "count": new_count,
                    "emoji": primary_emoji,
                }
        finally:
            self._release_lock_entry(lock_key, lock)
