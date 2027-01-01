"""Contacts, OpenIM, session unread/mute, emoticon, and avatar repository backed by `SQLCipherPool`."""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from wechat_box.dat_decrypt import detect_media_mime
from wechat_box.parser import extract_protobuf_strings
from wechat_box.sqlcipher_pool import SQLCipherPool, decompress_wcdb_field

_TRAILING_NUM_PARENS_RE = re.compile(r"\s*[\(（]\s*\d+\s*[\)）]\s*$")
_BUILTIN_LOCALIZED_TITLES: dict[str, tuple[str, ...]] = {
    "filehelper": ("文件传输助手", "File Transfer", "檔案傳輸助手"),
    "weixin": ("微信团队", "Weixin Team", "WeChat Team", "微信團隊"),
}

logger = logging.getLogger(__name__)


class ContactsRepository:
    """Manages cached contact, session, emoticon, and head-image queries with dirty-DB skipping."""

    def __init__(
        self,
        pool: SQLCipherPool,
        *,
        db_sig_fn: Callable[[str], tuple[int, int, int, int] | None],
        emit_event_fn: Callable[[str, dict[str, Any]], int],
        on_ready_fn: Callable[[], None],
        get_self_wxid_fn: Callable[[], str],
        set_self_wxid_fn: Callable[[str], None],
        get_self_nickname_fn: Callable[[], str],
        set_self_nickname_fn: Callable[[str], None],
    ) -> None:
        self.pool = pool
        self._db_sig_fn = db_sig_fn
        self._emit_event = emit_event_fn
        self._on_ready = on_ready_fn
        self._get_self_wxid = get_self_wxid_fn
        self._set_self_wxid = set_self_wxid_fn
        self._get_self_nickname = get_self_nickname_fn
        self._set_self_nickname = set_self_nickname_fn

        self.contacts_cache: dict[str, dict[str, Any]] = {}
        self.contacts_loaded_at: float = 0.0
        self.contacts_initial_synced: bool = False
        self.emoticon_cache: OrderedDict[str, dict[str, str]] = OrderedDict()
        self._emoticon_cache_max: int = 256
        self._emoticon_tables_cache: list[tuple[str, str]] | None = None
        self.emoticon_loaded_at: float = 0.0

        self.session_unreads: dict[str, int] = {}
        self.session_timestamps: dict[str, int] = {}
        self.session_mutes: dict[str, bool] = {}
        self.session_initial_synced: bool = False
        self._suppressed_session_reads: dict[str, float] = {}

        self._db_sigs: dict[str, tuple[int, int, int, int]] = {}

    def reset_account_state(self) -> None:
        """Clear all cached contact, session, emoticon, and DB-signature state on account switch."""
        self.contacts_cache.clear()
        self.contacts_loaded_at = 0.0
        self.contacts_initial_synced = False
        self.emoticon_cache.clear()
        self._emoticon_tables_cache = None
        self.emoticon_loaded_at = 0.0
        self.session_unreads.clear()
        self.session_timestamps.clear()
        self.session_mutes.clear()
        self.session_initial_synced = False
        self._suppressed_session_reads.clear()
        self._db_sigs.clear()

    # ------------------------------------------------------------------
    # Database discovery
    # ------------------------------------------------------------------

    def find_contact_db(self) -> str | None:
        dbs = self.pool.list_databases()
        for db in dbs:
            if Path(db).name.lower() == "contact.db":
                return db
        for db in dbs:
            name = Path(db).name.lower()
            if "contact" in name and "openim" not in name:
                return db
        return None

    def find_openim_contact_db(self) -> str | None:
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if name in ("openim_contact.db", "openim.db") or "openim" in name:
                return db
        return None

    def find_emoticon_db(self) -> str | None:
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if name in ("emoticon.db", "emotion.db") or "emoticon" in name or "emotion" in name:
                return db
        return None

    def find_head_image_db(self) -> str | None:
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if "head_image" in name or "avatar" in name:
                return db
        return None

    def find_session_db(self) -> str | None:
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if name == "session.db":
                return db
        for db in self.pool.list_databases():
            name = Path(db).name.lower()
            if "session" in name and not name.endswith("fts.db"):
                return db
        return None

    def _is_db_dirty(self, db_rel: str | None) -> tuple[bool, tuple[int, int, int, int] | None]:
        if not db_rel:
            return False, None
        sig = self._db_sig_fn(db_rel)
        if sig is None:
            return True, None
        return self._db_sigs.get(db_rel) != sig, sig

    def _mark_db_sig(self, db_rel: str | None, sig: tuple[int, int, int, int] | None) -> None:
        if db_rel and sig is not None:
            self._db_sigs[db_rel] = sig

    # ------------------------------------------------------------------
    # Session polling
    # ------------------------------------------------------------------

    def read_session_rows(self, *, force: bool = False) -> tuple[dict[str, dict[str, Any]], bool]:
        """Read `SessionTable` / `session` rows from `session.db`, updating `self.session_mutes`."""
        sess_db = self.find_session_db()
        if not sess_db:
            return {}, False
        dirty, sig = self._is_db_dirty(sess_db)
        if not force and self.session_initial_synced and not dirty:
            return {}, True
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
                self.session_mutes[wxid] = is_mute

            out[wxid] = {
                "unread_count": unread,
                "last_timestamp": last_ts,
                "is_mute": is_mute,
            }
        self._mark_db_sig(sess_db, sig)
        return out, True

    def suppress_session_read(self, thread_id: str, *, duration_sec: float = 8.0) -> None:
        """Temporarily suppress passive `session.read` emission caused by background desktop UI chat switching."""
        tid = (thread_id or "").strip()
        if not tid:
            return
        now = time.monotonic()
        for k in [k for k, exp in self._suppressed_session_reads.items() if exp <= now]:
            self._suppressed_session_reads.pop(k, None)
        if duration_sec <= 0:
            self._suppressed_session_reads.pop(tid, None)
            return
        self._suppressed_session_reads[tid] = now + float(duration_sec)

    def poll_session_updates(
        self,
        incoming_ts_by_thread: dict[str, int] | None = None,
        *,
        force: bool = False,
    ) -> tuple[int, bool]:
        """Poll `session.db` to detect mobile-read `unread_count > 0 -> 0` transitions (`session.read`)."""
        sess_db = self.find_session_db()
        if not sess_db:
            return 0, False
        dirty, _ = self._is_db_dirty(sess_db)
        if not force and self.session_initial_synced and not dirty and not incoming_ts_by_thread:
            return 0, True

        rows_by_wxid, readable = self.read_session_rows(force=force or bool(incoming_ts_by_thread) or dirty)
        if not readable:
            return 0, False
        if not rows_by_wxid and self.session_initial_synced:
            return 0, True

        if not self.session_initial_synced:
            for wxid, sinfo in rows_by_wxid.items():
                self.session_unreads[wxid] = int(sinfo["unread_count"])
                self.session_timestamps[wxid] = int(sinfo["last_timestamp"])
            self.session_initial_synced = True
            return 0, True

        emitted = 0
        inc_map = incoming_ts_by_thread or {}
        for wxid, sinfo in rows_by_wxid.items():
            curr_unread = int(sinfo["unread_count"])
            curr_ts = int(sinfo["last_timestamp"])
            prev_unread = self.session_unreads.get(wxid, 0)
            prev_ts = self.session_timestamps.get(wxid, 0)
            inc_ts = int(inc_map.get(wxid, 0))

            fast_phone_read = bool(inc_ts > 0 and curr_unread == 0 and curr_ts > prev_ts and curr_ts >= inc_ts)
            if (prev_unread > 0 and curr_unread == 0) or fast_phone_read:
                suppressed_until = self._suppressed_session_reads.pop(wxid, 0.0)
                if suppressed_until <= time.monotonic():
                    self._emit_event(
                        "session.read",
                        {
                            "thread_id": wxid,
                            "timestamp": curr_ts or int(time.time()),
                        },
                    )
                    emitted += 1

            self.session_unreads[wxid] = curr_unread
            self.session_timestamps[wxid] = curr_ts

        return emitted, True

    # ------------------------------------------------------------------
    # Emoticons
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_emoticon_row(row: dict[str, Any], prev: dict[str, str] | None = None) -> dict[str, str] | None:
        cdn_url = str(row.get("cdn_url") or row.get("cdnUrl") or row.get("cdnurl") or "").strip()
        extern_url = str(row.get("extern_url") or row.get("externUrl") or row.get("externurl") or "").strip()
        thumb_url = str(row.get("thumb_url") or row.get("thumbUrl") or row.get("thumburl") or "").strip()
        encrypt_url = str(row.get("encrypt_url") or row.get("encryptUrl") or row.get("encrypturl") or "").strip()
        aes_key = str(row.get("aes_key") or row.get("aesKey") or row.get("aeskey") or "").strip()
        if not (cdn_url or extern_url or thumb_url or encrypt_url):
            for blob_col in ("packed_info", "packed_info_data", "ext_info", "extra_info", "info", "buffer"):
                raw_blob = row.get(blob_col)
                if not raw_blob:
                    continue
                dec_blob = decompress_wcdb_field(raw_blob)
                if not isinstance(dec_blob, (bytes, bytearray)):
                    continue
                for s_val in extract_protobuf_strings(bytes(dec_blob)):
                    su = s_val.strip()
                    if su.startswith(("http://", "https://")):
                        if not cdn_url:
                            cdn_url = su
                        elif not extern_url and su != cdn_url:
                            extern_url = su
                        elif not encrypt_url and su not in (cdn_url, extern_url):
                            encrypt_url = su
        if not (cdn_url or extern_url or thumb_url or encrypt_url or aes_key):
            return None
        base = prev or {}
        return {
            "cdn_url": cdn_url or base.get("cdn_url", ""),
            "extern_url": extern_url or base.get("extern_url", ""),
            "thumb_url": thumb_url or base.get("thumb_url", ""),
            "encrypt_url": encrypt_url or base.get("encrypt_url", ""),
            "aes_key": aes_key or base.get("aes_key", ""),
        }

    def _get_emoticon_tables(self, emo_db: str) -> list[tuple[str, str]]:
        if self._emoticon_tables_cache is not None:
            return self._emoticon_tables_cache
        try:
            tables = [
                str(r["name"])
                for r in self.pool.query(emo_db, "SELECT name FROM sqlite_master WHERE type='table'")
                if r.get("name")
            ]
        except Exception as exc:
            logger.debug("Emoticon DB table list failed on %s: %s", emo_db, exc)
            return []

        resolved: list[tuple[str, str]] = []
        for tname in tables:
            tlow = tname.lower()
            if "emoticon" not in tlow and "emotion" not in tlow and "emoji" not in tlow:
                continue
            try:
                cols = [
                    str(r["name"])
                    for r in self.pool.query(emo_db, f'PRAGMA table_info("{tname}")')
                    if r.get("name")
                ]
            except Exception:
                continue
            md5_col = next((c for c in cols if c.lower() == "md5"), "")
            if md5_col:
                resolved.append((tname, md5_col))
        self._emoticon_tables_cache = resolved
        return resolved

    def _put_emoticon_cache(self, md5: str, meta: dict[str, str]) -> None:
        self.emoticon_cache[md5] = meta
        self.emoticon_cache.move_to_end(md5)
        while len(self.emoticon_cache) > self._emoticon_cache_max:
            self.emoticon_cache.popitem(last=False)

    def refresh_emoticon_cache_if_needed(self, *, force: bool = False) -> None:
        emo_db = self.find_emoticon_db()
        if not emo_db:
            return
        dirty, sig = self._is_db_dirty(emo_db)
        if force or dirty:
            self.emoticon_cache.clear()
            self._emoticon_tables_cache = None
            self._mark_db_sig(emo_db, sig)
        self.emoticon_loaded_at = time.monotonic()

    def lookup_emoticon(self, md5: str) -> dict[str, str] | None:
        """Look up sticker CDN/thumb URL metadata on-demand by MD5 from `emoticon.db` with bounded LRU caching."""
        clean_md5 = (md5 or "").strip().lower()
        if not clean_md5:
            return None
        emo_db = self.find_emoticon_db()
        if not emo_db:
            return None
        dirty, sig = self._is_db_dirty(emo_db)
        if dirty:
            self.emoticon_cache.clear()
            self._emoticon_tables_cache = None
            self._mark_db_sig(emo_db, sig)
            self.emoticon_loaded_at = time.monotonic()

        hit = self.emoticon_cache.get(clean_md5)
        if hit is not None:
            self.emoticon_cache.move_to_end(clean_md5)
            return hit

        tables = self._get_emoticon_tables(emo_db)
        merged: dict[str, str] | None = None
        for tname, md5_col in tables:
            try:
                rows = self.pool.query(
                    emo_db,
                    f'SELECT * FROM "{tname}" WHERE "{md5_col}" = ? OR lower("{md5_col}") = ? LIMIT 4',
                    (clean_md5, clean_md5),
                )
            except Exception:
                continue
            for row in rows:
                parsed = self._parse_emoticon_row(row, merged)
                if parsed is not None:
                    merged = parsed

        self.emoticon_loaded_at = time.monotonic()
        if merged is not None:
            self._put_emoticon_cache(clean_md5, merged)
        return merged

    def enrich_sticker_cdn_meta(self, data: dict[str, Any], media_hints: dict[str, Any]) -> None:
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
        if emo.get("extern_url") and not media.get("extern_url"):
            media["extern_url"] = emo["extern_url"]
            media_hints.setdefault("extern_url", emo["extern_url"])
        if emo.get("thumb_url") and not media.get("thumb_url"):
            media["thumb_url"] = emo["thumb_url"]
        if emo.get("encrypt_url") and not media.get("encrypt_url"):
            media["encrypt_url"] = emo["encrypt_url"]
        if emo.get("aes_key") and not media.get("aes_key"):
            media["aes_key"] = emo["aes_key"]

    def enrich_chat_history_stickers(self, chat_history: dict[str, Any] | None) -> None:
        """Recursively enrich `49/19` chat-history sticker sub-items with `emoticon.db` CDN/AES metadata."""
        if not isinstance(chat_history, dict):
            return

        def _walk(nodes: Any) -> None:
            if not isinstance(nodes, list):
                return
            for entry in nodes:
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") == "sticker":
                    md5 = str(entry.get("md5") or "").strip().lower()
                    if md5:
                        emo = self.lookup_emoticon(md5)
                        if emo:
                            for url_key in ("cdn_url", "extern_url", "encrypt_url", "thumb_url"):
                                u_val = str(emo.get(url_key) or "").strip()
                                if u_val.startswith(("http://", "https://")) and not entry.get(url_key):
                                    entry[url_key] = u_val
                            if emo.get("aes_key") and not entry.get("aes_key"):
                                entry["aes_key"] = emo["aes_key"]
                            if not entry.get("sticker_url"):
                                primary = (
                                    entry.get("cdn_url")
                                    or entry.get("extern_url")
                                    or entry.get("encrypt_url")
                                    or entry.get("thumb_url")
                                    or ""
                                )
                                if primary:
                                    entry["sticker_url"] = primary
                nested = entry.get("nested_items")
                if isinstance(nested, list) and nested:
                    _walk(nested)

        _walk(chat_history.get("items"))

    # ------------------------------------------------------------------
    # Contacts, identity & avatars
    # ------------------------------------------------------------------

    def resolve_sender_name(self, wxid: str) -> str:
        if not wxid:
            return ""
        self_wxid = self._get_self_wxid()
        self_nick = self._get_self_nickname()
        if wxid == self_wxid and self_nick:
            return self_nick
        contact = self.contacts_cache.get(wxid)
        if contact:
            return contact.get("remark") or contact.get("nickname") or wxid
        return wxid

    def _load_openim_contacts(self) -> tuple[dict[str, dict[str, Any]], str | None, tuple[int, int, int, int] | None]:
        openim_db = self.find_openim_contact_db()
        if not openim_db:
            return {}, None, None
        _, sig = self._is_db_dirty(openim_db)
        try:
            tables = {
                str(r["name"])
                for r in self.pool.query(openim_db, "SELECT name FROM sqlite_master WHERE type='table'")
                if r.get("name")
            }
        except Exception:
            return {}, openim_db, None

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
        return out, openim_db, sig

    def refresh_contacts_if_needed(self, *, force: bool = False) -> None:
        contact_db = self.find_contact_db()
        openim_db = self.find_openim_contact_db()
        sess_db = self.find_session_db()

        c_dirty, c_sig = self._is_db_dirty(contact_db)
        o_dirty, _ = self._is_db_dirty(openim_db)
        s_dirty, _ = self._is_db_dirty(sess_db)

        if not force and self.contacts_cache:
            if not c_dirty and not o_dirty and not s_dirty:
                return
            if (time.monotonic() - self.contacts_loaded_at) < 5.0 and not c_dirty and not o_dirty:
                return

        openim_entries, _, o_sig = self._load_openim_contacts()
        if s_dirty or not self.session_initial_synced or force:
            self.read_session_rows(force=force or s_dirty)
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
            avatar_url = str(
                row.get("big_head_url") or row.get("small_head_url") or row.get("avatar_url") or ""
            ).strip()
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
                for p in (
                    country if country.upper() not in ("", "CN", "CHN", "CHINA") and country != "中国" else "",
                    province,
                    city,
                )
                if p
            ]
            region = " ".join(dict.fromkeys(reg_parts))
            verify_flag = int(row.get("verify_flag") or row.get("cert_flag") or 0)
            is_oa = wxid.startswith("gh_") or (
                not wxid.endswith("@chatroom") and not wxid.endswith("@openim") and verify_flag >= 8
            )
            contact_type_bits = int(row.get("type") or 0)
            contact_flag_bits = int(row.get("flag") or row.get("chatroom_flag") or 0)
            explicit_mute = row.get("is_muted", row.get("is_mute", row.get("mute_flag")))
            is_muted = bool(
                ((contact_type_bits & 0x200) != 0)
                or ((contact_flag_bits & 0x200) != 0)
                or (bool(int(explicit_mute)) if explicit_mute is not None else False)
                or bool(room_meta.get(wxid, {}).get("is_muted"))
                or bool(self.session_mutes.get(wxid, False))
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

        prev_contacts = self.contacts_cache
        was_synced = self.contacts_initial_synced
        self.contacts_cache = contacts
        self.contacts_loaded_at = time.monotonic()
        self.contacts_initial_synced = True
        self._mark_db_sig(contact_db, c_sig)
        self._mark_db_sig(openim_db, o_sig)
        if contacts:
            self._on_ready()
        self.infer_self_identity()

        if was_synced:
            for wxid, entry in contacts.items():
                old = prev_contacts.get(wxid)
                if old is None:
                    if entry.get("remark") or entry.get("nickname") or entry.get("alias"):
                        self._emit_event("contact.updated", entry)
                elif (
                    old.get("remark") != entry.get("remark")
                    or old.get("nickname") != entry.get("nickname")
                    or old.get("alias") != entry.get("alias")
                    or old.get("avatar_url") != entry.get("avatar_url")
                    or old.get("is_muted") != entry.get("is_muted")
                ):
                    self._emit_event("contact.updated", entry)

    def infer_self_identity(self) -> None:
        """Auto-discover `self_wxid` and `self_nickname` from account directory & contacts."""
        self_wxid = self._get_self_wxid()
        if not self_wxid:
            parent_name = self.pool.db_storage_dir.parent.name.strip()
            if parent_name:
                if parent_name in self.contacts_cache:
                    self_wxid = parent_name
                    self._set_self_wxid(self_wxid)
                else:
                    prefix_matches = [
                        wxid
                        for wxid in self.contacts_cache
                        if not wxid.endswith("@chatroom")
                        and not wxid.startswith("gh_")
                        and parent_name.startswith(f"{wxid}_")
                    ]
                    if prefix_matches:
                        self_wxid = max(prefix_matches, key=len)
                        self._set_self_wxid(self_wxid)
                    elif parent_name.startswith("wxid_"):
                        m = re.match(r"^(wxid_.+)_[0-9a-fA-F]{4}$", parent_name)
                        self_wxid = m.group(1) if m else parent_name
                        self._set_self_wxid(self_wxid)

        if self_wxid and not self._get_self_nickname():
            self_contact = self.contacts_cache.get(self_wxid)
            if self_contact and self_contact.get("nickname"):
                self._set_self_nickname(str(self_contact["nickname"]))

    def get_contacts(self) -> list[dict[str, Any]]:
        self.refresh_contacts_if_needed(force=True)
        return sorted(self.contacts_cache.values(), key=lambda c: c["wxid"])

    def _extract_raw_group_members(
        self,
        room_id: str,
        *,
        contact_db: str | None = None,
        ctables: set[str] | None = None,
    ) -> list[tuple[str, str, str]]:
        """Read `(wxid, raw_display_name, raw_nickname)` rows for `room_id`, preserving first-seen `wxid` order."""
        resolved_db = contact_db if contact_db is not None else self.find_contact_db()
        if resolved_db is None:
            return []

        order: list[str] = []
        by_wxid: dict[str, tuple[str, str]] = {}

        def _record(wxid: str, raw_disp: str, raw_nick: str) -> None:
            clean_id = wxid.strip()
            if not clean_id:
                return
            d_val = raw_disp.strip()
            n_val = raw_nick.strip()
            if clean_id not in by_wxid:
                order.append(clean_id)
                by_wxid[clean_id] = (d_val, n_val)
            else:
                prev_d, prev_n = by_wxid[clean_id]
                by_wxid[clean_id] = (prev_d or d_val, prev_n or n_val)

        try:
            tables = (
                ctables
                if ctables is not None
                else {
                    str(r["name"])
                    for r in self.pool.query(
                        resolved_db, "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                    if r.get("name")
                }
            )
            if "chatroom_member" in tables:
                rows = self.pool.query(
                    resolved_db,
                    "SELECT * FROM chatroom_member WHERE room_id = ?",
                    (room_id,),
                )
                for row in rows:
                    wxid = str(row.get("wxid") or row.get("username") or "").strip()
                    if not wxid:
                        continue
                    _record(
                        wxid,
                        str(row.get("display_name") or ""),
                        str(row.get("nickname") or ""),
                    )
            if not order and "chat_room" in tables:
                rows = self.pool.query(
                    resolved_db,
                    "SELECT * FROM chat_room WHERE username = ?",
                    (room_id,),
                )
                if rows:
                    r = rows[0]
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
                        d_name = disp_names[idx].strip() if idx < len(disp_names) else ""
                        _record(wxid, d_name, "")
        except Exception as exc:
            logger.debug("Raw group member query failed for %s: %s", room_id, exc)
            return []

        return [(w, by_wxid[w][0], by_wxid[w][1]) for w in order]

    def _synthesize_unnamed_group_title(
        self,
        room_id: str,
        *,
        contact_db: str | None = None,
        ctables: set[str] | None = None,
    ) -> tuple[str, int, str]:
        """Synthesize `(temp_title, total_member_count, error_reason)` for an unnamed `@chatroom`."""
        self.infer_self_identity()
        self_wxid = (self._get_self_wxid() or "").strip()
        if not self_wxid:
            return ("", 0, "missing_self_identity")

        raw_members = self._extract_raw_group_members(room_id, contact_db=contact_db, ctables=ctables)
        dedup_count = len(raw_members)
        room_contact = self.contacts_cache.get(room_id) or {}
        declared_count = int(room_contact.get("member_count") or 0)
        if declared_count > 0 and dedup_count != declared_count:
            return ("", dedup_count, "member_count_mismatch")
        if dedup_count <= 0:
            return ("", 0, "incomplete_member_names")

        names: list[str] = []
        saw_self = False
        for m_wxid, raw_disp, raw_nick in raw_members:
            if m_wxid == self_wxid:
                saw_self = True
                continue
            c = self.contacts_cache.get(m_wxid) or {}
            c_remark = str(c.get("remark") or "").strip()
            c_nick = str(c.get("nickname") or "").strip()
            eff = (raw_disp or c_remark or raw_nick or c_nick).strip()
            if not eff or eff == m_wxid:
                return ("", dedup_count, "incomplete_member_names")
            names.append(eff)

        if not saw_self:
            return ("", dedup_count, "missing_self_identity")
        if not names:
            return ("", dedup_count, "incomplete_member_names")

        return ("、".join(names), dedup_count, "")

    def resolve_contact_target(self, thread_id: str, *, force_refresh: bool = False) -> dict[str, Any] | None:
        self.refresh_contacts_if_needed(force=force_refresh)
        contact = self.contacts_cache.get(thread_id)
        if contact is None and not force_refresh:
            self.refresh_contacts_if_needed(force=True)
            contact = self.contacts_cache.get(thread_id)
        if contact is None:
            return None

        all_contacts = list(self.contacts_cache.values())
        alias = contact["alias"]
        remark = contact["remark"]
        nickname = contact["nickname"]
        is_group = bool(contact["is_group"])

        if is_group and not remark and not nickname and not alias:
            contact_db = self.find_contact_db()
            ctables: set[str] | None = None
            if contact_db is not None:
                try:
                    ctables = {
                        str(r["name"])
                        for r in self.pool.query(
                            contact_db, "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                        if r.get("name")
                    }
                except Exception:
                    ctables = None

            temp_title, member_count, err_reason = self._synthesize_unnamed_group_title(
                thread_id,
                contact_db=contact_db,
                ctables=ctables,
            )
            if err_reason:
                return {
                    "thread_id": thread_id,
                    "search_term": "",
                    "expected_titles": [],
                    "is_group": True,
                    "unique_display_title": "",
                    "is_temporary_title": True,
                    "expected_member_count": member_count or None,
                    "require_member_count": True,
                    "ambiguous_reason": err_reason,
                }

            same_title_diff_count_group = False
            for other in all_contacts:
                other_id = other["wxid"]
                if other_id == thread_id:
                    continue
                o_rem = other["remark"]
                o_nick = other["nickname"]
                o_alias = other["alias"]
                o_is_group = bool(other["is_group"])
                if o_is_group and not o_rem and not o_nick and not o_alias:
                    o_title, o_count, o_err = self._synthesize_unnamed_group_title(
                        other_id,
                        contact_db=contact_db,
                        ctables=ctables,
                    )
                    if not o_err and o_title == temp_title:
                        if o_count <= 0 or o_count == member_count:
                            return {
                                "thread_id": thread_id,
                                "search_term": "",
                                "expected_titles": [],
                                "is_group": True,
                                "unique_display_title": "",
                                "is_temporary_title": True,
                                "expected_member_count": member_count,
                                "require_member_count": True,
                                "ambiguous_reason": "duplicate_temporary_title",
                            }
                        same_title_diff_count_group = True
                else:
                    o_primary = o_rem or o_nick
                    if o_primary == temp_title or o_rem == temp_title or o_nick == temp_title:
                        if not o_is_group:
                            return {
                                "thread_id": thread_id,
                                "search_term": "",
                                "expected_titles": [],
                                "is_group": True,
                                "unique_display_title": "",
                                "is_temporary_title": True,
                                "expected_member_count": member_count,
                                "require_member_count": True,
                                "ambiguous_reason": "duplicate_temporary_title",
                            }
                        o_mcount = int(other.get("member_count") or 0)
                        if o_mcount <= 0 or o_mcount == member_count:
                            return {
                                "thread_id": thread_id,
                                "search_term": "",
                                "expected_titles": [],
                                "is_group": True,
                                "unique_display_title": "",
                                "is_temporary_title": True,
                                "expected_member_count": member_count,
                                "require_member_count": True,
                                "ambiguous_reason": "duplicate_temporary_title",
                            }
                        same_title_diff_count_group = True

            ends_with_num_parens = _TRAILING_NUM_PARENS_RE.search(temp_title) is not None
            require_count = same_title_diff_count_group or ends_with_num_parens
            return {
                "thread_id": thread_id,
                "search_term": temp_title,
                "expected_titles": [temp_title],
                "is_group": True,
                "unique_display_title": "" if require_count else temp_title,
                "is_temporary_title": True,
                "expected_member_count": member_count,
                "require_member_count": require_count,
                "ambiguous_reason": "",
            }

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
        builtin_titles = _BUILTIN_LOCALIZED_TITLES.get(thread_id, ())
        for title in builtin_titles:
            if title and title not in expected_titles:
                expected_titles.append(title)
        if not expected_titles:
            expected_titles.append(thread_id)

        primary_display = remark or nickname
        unique_display_titles: list[str] = []
        candidate_unique_titles = (
            (primary_display, *builtin_titles) if builtin_titles else (primary_display,)
        )
        for cand_title in candidate_unique_titles:
            if not cand_title or cand_title in unique_display_titles:
                continue
            other_hits = sum(
                1
                for c in all_contacts
                if c["wxid"] != thread_id
                and (
                    (c["remark"] or c["nickname"]) == cand_title
                    or c["remark"] == cand_title
                    or c["nickname"] == cand_title
                )
            )
            if other_hits == 0:
                unique_display_titles.append(cand_title)
        unique_display_title = unique_display_titles[0] if unique_display_titles else ""

        search_terms: list[str] = []
        for st in (
            (search_term, *builtin_titles, thread_id)
            if builtin_titles
            else (search_term,)
        ):
            if st and st not in search_terms:
                search_terms.append(st)

        res_target: dict[str, Any] = {
            "thread_id": thread_id,
            "search_term": search_term,
            "expected_titles": expected_titles,
            "is_group": is_group,
            "unique_display_title": unique_display_title,
        }
        if len(unique_display_titles) > 1:
            res_target["unique_display_titles"] = unique_display_titles
        if len(search_terms) > 1:
            res_target["search_terms"] = search_terms
        return res_target

    def get_group_members(self, room_id: str) -> dict[str, Any] | None:
        self.refresh_contacts_if_needed(force=False)
        contact_db = self.find_contact_db()
        group_contact = self.contacts_cache.get(room_id)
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
                        c = self.contacts_cache.get(wxid, {})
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
                                c = self.contacts_cache.get(wxid, {})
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
        head_db = self.find_head_image_db()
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

    def find_friend_contact(self, wxid: str = "", *, nickname: str = "") -> dict[str, Any] | None:
        self.refresh_contacts_if_needed(force=True)
        clean_wxid = (wxid or "").strip()
        if clean_wxid and not clean_wxid.startswith("v3_"):
            hit = self.contacts_cache.get(clean_wxid)
            if hit is not None and not hit.get("is_group") and not hit.get("is_official_account"):
                return hit
        clean_nick = (nickname or "").strip()
        if clean_nick:
            for c in self.contacts_cache.values():
                if c.get("is_group") or c.get("is_official_account"):
                    continue
                if c.get("nickname") == clean_nick or c.get("remark") == clean_nick:
                    return c
        return None
