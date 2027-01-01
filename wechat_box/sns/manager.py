"""WeChat 4.x Moments `SnsManager`: SQLite reader, streaming CDN decrypt cache, and upload staging."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import shutil
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from wechat_box.parser.protobuf import extract_protobuf_strings, parse_protobuf_fields
from wechat_box.sns.isaac64 import (
    SnsError,
    _clean_meta_attr,
    decrypt_sns_media_file,
    detect_sns_media_mime,
    parse_isaac64_seed_u64,
)
from wechat_box.sns.xml_parser import (
    _int_val,
    _is_video_cdn_url,
    build_sns_media_url,
    is_allowed_sns_cdn_url,
    normalize_sns_cache_key,
    parse_timeline_xml,
    sns_id_to_seconds,
    strip_internal_moment_fields,
    tid_to_u64,
    u64_to_signed64,
)
from wechat_box.sqlcipher_pool import SQLCipherPool, decompress_wcdb_field

logger = logging.getLogger(__name__)

_SNS_MEDIA_MAX_BYTES = 96 * 1024 * 1024
_SNS_MEDIA_DISK_CACHE_MAX_ITEMS = 512
_SNS_MEDIA_DISK_CACHE_MAX_BYTES = 512 * 1024 * 1024
_SNS_UPLOAD_TTL_SEC = 3600.0
_SNS_UPLOAD_MAX_ITEMS = 64
_SNS_UPLOAD_ORPHAN_MAX_AGE_SEC = 24 * 3600.0

_MIME_TO_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/x-wxgf": ".wxgf",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/3gpp": ".3gp",
}

_EXT_TO_MIME: dict[str, str] = {ext: mime for mime, ext in _MIME_TO_EXT.items()}


@dataclass(frozen=True)
class ResolvedCdnMediaOverride:
    """Fresh CDN `(raw_url, token, key / raw_keystream)` recovered from live WeChatAppEx memory."""

    raw_url: str
    token: str = ""
    key: str = ""
    raw_keystream: bytes | None = None


class SnsManager:
    """High-level WeChat 4.x Moments service backed by `SQLCipherPool`."""

    def __init__(
        self,
        pool: SQLCipherPool,
        *,
        cache_dir: Path | None = None,
        staging_dir: Path | None = None,
        self_wxid_fn: Callable[[], str] | None = None,
        contact_name_fn: Callable[[str], str] | None = None,
        http_client: Any = None,
        allow_test_hosts: bool = False,
        max_cache_items: int = _SNS_MEDIA_DISK_CACHE_MAX_ITEMS,
        max_cache_bytes: int = _SNS_MEDIA_DISK_CACHE_MAX_BYTES,
        channels_key_provider_factory: Callable[
            [dict[str, Any]],
            Callable[[bytes], Awaitable[str | bytes | ResolvedCdnMediaOverride | None]] | None,
        ]
        | None = None,
    ) -> None:
        self.pool = pool
        self._self_wxid_fn = self_wxid_fn or (lambda: "")
        self._contact_name_fn = contact_name_fn
        self._http_client = http_client
        self._owns_http_client = http_client is None
        self.allow_test_hosts = allow_test_hosts
        self._max_cache_items = max(1, int(max_cache_items))
        self._max_cache_bytes = max(1024, int(max_cache_bytes))
        self._channels_key_provider_factory = channels_key_provider_factory

        base_tmp = (
            Path(staging_dir)
            if staging_dir is not None
            else (pool.db_storage_dir.parent / ".wxbridge_sns")
        )
        self.cache_dir = Path(cache_dir) if cache_dir is not None else (base_tmp / "media_cache")
        self.uploads_dir = base_tmp / "uploads"

        self._media_index: OrderedDict[str, tuple[Path, str, int]] = OrderedDict()
        self._media_cache_bytes = 0
        self._media_locks: dict[str, asyncio.Lock] = {}

        self._uploads: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._feed_read_up_to: int = 0
        self._notices_read_up_to: int = 0

        self._rehydrate_disk_cache()
        self._sweep_orphan_uploads()

    def _rehydrate_disk_cache(self) -> None:
        """Scan `self.cache_dir` on startup to rebuild LRU index ordered by mtime and sweep stale temps."""
        if not self.cache_dir.is_dir():
            return
        entries: list[tuple[int, str, Path, int]] = []
        try:
            for item in self.cache_dir.iterdir():
                if not item.is_file():
                    continue
                if item.name.startswith(".") and item.name.endswith(".tmp"):
                    item.unlink(missing_ok=True)
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                if st.st_size <= 0:
                    item.unlink(missing_ok=True)
                    continue
                entries.append((st.st_mtime_ns, item.name, item, st.st_size))
        except OSError:
            return

        entries.sort(key=lambda tup: (tup[0], tup[1]))
        for _, _, path, size in entries:
            ext = path.suffix.lower()
            mime = _EXT_TO_MIME.get(ext, "")
            if not mime:
                try:
                    with path.open("rb") as fh:
                        mime = detect_sns_media_mime(fh.read(32)) or "application/octet-stream"
                except OSError:
                    mime = "application/octet-stream"
            cache_key = path.stem
            if prev := self._media_index.pop(cache_key, None):
                self._media_cache_bytes = max(0, self._media_cache_bytes - prev[2])
                if prev[0] != path:
                    prev[0].unlink(missing_ok=True)
            self._media_index[cache_key] = (path, mime, size)
            self._media_cache_bytes += size

        self._evict_disk_cache()

    def _sweep_orphan_uploads(self, *, max_age_sec: float = _SNS_UPLOAD_ORPHAN_MAX_AGE_SEC) -> None:
        """Remove orphan staged upload directories/files left over across restarts older than 24h."""
        if not self.uploads_dir.is_dir():
            return
        cutoff = time.time() - max(0.0, float(max_age_sec))
        try:
            for child in self.uploads_dir.iterdir():
                try:
                    st = child.stat()
                except OSError:
                    continue
                if st.st_mtime < cutoff:
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
        except OSError:
            pass

    @property
    def self_wxid(self) -> str:
        return str(self._self_wxid_fn() or "").strip()

    async def close(self) -> None:
        if self._owns_http_client and self._http_client is not None:
            client, self._http_client = self._http_client, None
            aclose = getattr(client, "aclose", None)
            if callable(aclose):
                await aclose()
            else:
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    await close_fn()

    def _get_http_client(self) -> Any:
        if self._http_client is None:
            self._http_client = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=25.0, connect=8.0),
                trust_env=True,
            )
        return self._http_client

    def find_sns_db(self) -> str | None:
        dbs = self.pool.list_databases()
        for rel in dbs:
            if Path(rel).name.lower() == "sns.db":
                return rel
        for rel in dbs:
            if "sns" in Path(rel).name.lower() and not rel.lower().endswith("fts.db"):
                return rel
        return None

    def _list_tables(self, db_rel: str) -> list[str]:
        try:
            rows = self.pool.query(db_rel, "SELECT name FROM sqlite_master WHERE type='table'")
            return [str(r["name"]) for r in rows if r.get("name")]
        except Exception as exc:
            logger.debug("Failed listing tables in %s: %s", db_rel, exc)
            return []

    def _table_columns(self, db_rel: str, table_name: str) -> set[str]:
        try:
            rows = self.pool.query(db_rel, f'PRAGMA table_info("{table_name}")')
            return {str(r["name"]) for r in rows if r.get("name")}
        except Exception:
            return set()

    def _find_timeline_table(self, db_rel: str) -> str | None:
        tables = self._list_tables(db_rel)
        for preferred in ("SnsTimeLine", "sns_timeline", "SnsTimeline"):
            if preferred in tables:
                return preferred
        for t in tables:
            if "timeline" in t.lower():
                return t
        return None

    def _find_message_table(self, db_rel: str) -> str | None:
        tables = self._list_tables(db_rel)
        for preferred in ("SnsMessage_tmp3", "SnsMessage", "SnsComment", "sns_message"):
            if preferred in tables:
                return preferred
        for t in tables:
            tl = t.lower()
            if "snsmessage" in tl or "snscomment" in tl:
                return t
        return None

    def _parse_timeline_row(self, row: dict[str, Any]) -> dict[str, Any] | None:
        raw_tid = row.get("tid", row.get("sns_id", row.get("feed_id", 0)))
        author = str(row.get("user_name") or row.get("username") or "").strip()
        ctime = _int_val(row.get("create_time", 0))
        content = row.get("content") if "content" in row else row.get("xml")
        return parse_timeline_xml(
            content,
            tid=raw_tid,
            author=author,
            create_time=ctime,
            self_wxid=self.self_wxid,
            contact_resolver=self._contact_name_fn,
        )

    def _merge_table_interactions(self, db_rel: str, posts: list[dict[str, Any]]) -> None:
        """Supplement `<LocalExtraInfo>` likes/comments with rows from `SnsMessage_tmp3` when matching `feed_id`."""
        if not posts:
            return
        msg_table = self._find_message_table(db_rel)
        if not msg_table:
            return
        cols = self._table_columns(db_rel, msg_table)
        if "feed_id" not in cols:
            return

        by_pid: dict[str, dict[str, Any]] = {str(p["id"]): p for p in posts if p.get("id")}
        if not by_pid:
            return

        signed_ids = [u64_to_signed64(int(pid, 10)) for pid in by_pid if pid.isdigit()]
        unsigned_ids = [int(pid, 10) for pid in by_pid if pid.isdigit() and int(pid, 10) < (1 << 63)]
        query_ids = sorted(set(signed_ids + unsigned_ids))
        if not query_ids:
            return

        placeholders = ",".join("?" for _ in query_ids)
        order_col = "local_id" if "local_id" in cols else ("create_time" if "create_time" in cols else "rowid")
        try:
            rows = self.pool.query(
                db_rel,
                f'SELECT * FROM "{msg_table}" WHERE feed_id IN ({placeholders}) ORDER BY "{order_col}" ASC',
                tuple(query_ids),
            )
        except Exception:
            return

        for row in rows:
            notice = self._row_to_notice(row)
            if notice is None:
                continue
            post = by_pid.get(notice["momentId"])
            if post is None:
                continue
            frm = notice["from"]
            fname = notice["fromName"]
            if notice["kind"] == "like":
                if frm and all(lk.get("user") != frm for lk in post["likes"]):
                    post["likes"].append({"user": frm, "name": fname})
                    if self.self_wxid and frm == self.self_wxid:
                        post["likedByMe"] = True
            elif notice["kind"] in ("comment", "reply"):
                cid = notice["commentId"] or notice["id"]
                txt = notice["text"]
                if any(
                    (cm.get("id") == cid and cid)
                    or (cm.get("user") == frm and cm.get("text") == txt)
                    for cm in post["comments"]
                ):
                    continue
                cm_entry: dict[str, Any] = {
                    "id": cid,
                    "user": frm,
                    "name": fname,
                    "text": txt,
                    "at": notice["at"],
                    "imageCount": 0,
                    "stickers": [],
                }
                if isinstance(notice.get("replyTo"), dict):
                    cm_entry["replyTo"] = dict(notice["replyTo"])
                post["comments"].append(cm_entry)

    def list_moments(
        self,
        *,
        author: str | None = None,
        before: str | None = None,
        pinned: bool = False,
        limit: int = 20,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        """List timeline or per-author Moments posts in reverse chronological (`tid_u64 DESC`) order."""
        cap = max(1, min(50, int(limit or 20)))
        sns_db = self.find_sns_db()
        if not sns_db:
            return {
                "items": [],
                "next": None,
                "notice": "本地尚未生成朋友圈数据库（可在下拉刷新后自动同步微信朋友圈）",
            }
        tl_table = self._find_timeline_table(sns_db)
        if not tl_table:
            return {"items": [], "next": None, "notice": ""}

        cols = self._table_columns(sns_db, tl_table)
        user_col = "user_name" if "user_name" in cols else ("username" if "username" in cols else "")
        where_parts: list[str] = []
        params: list[Any] = []
        clean_author = (author or "").strip()
        if clean_author and user_col:
            where_parts.append(f'"{user_col}" = ?')
            params.append(clean_author)

        before_u64 = tid_to_u64(before) if (before and str(before).strip().isdigit()) else None

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        sql = f'SELECT * FROM "{tl_table}" {where_sql} ORDER BY (tid < 0) DESC, tid DESC'
        if before_u64 is None and not pinned:
            sql += f" LIMIT {cap + 16}"
        else:
            sql += " LIMIT 500"

        try:
            rows = self.pool.query(sns_db, sql, tuple(params))
        except Exception as exc:
            logger.warning("Failed querying %s.%s: %s", sns_db, tl_table, exc)
            return {"items": [], "next": None, "notice": ""}

        matched: list[dict[str, Any]] = []
        has_more = False
        for row in rows:
            raw_tid = row.get("tid", 0)
            row_u64 = tid_to_u64(raw_tid)
            if before_u64 is not None and row_u64 >= before_u64:
                continue
            parsed = self._parse_timeline_row(row)
            if parsed is None:
                continue
            if clean_author and not user_col and parsed.get("author") != clean_author:
                continue
            if pinned and not parsed.get("pinned"):
                continue
            if len(matched) >= cap:
                has_more = True
                break
            matched.append(parsed)

        self._merge_table_interactions(sns_db, matched)
        next_cursor = str(matched[-1]["id"]) if (has_more and matched) else None
        items_out = matched if include_internal else [strip_internal_moment_fields(p) for p in matched]
        notice = ""
        if clean_author and not items_out and before_u64 is None and not pinned:
            notice = "本地朋友圈缓存中暂无该好友的动态（零注入模式仅展示桌面端微信已同步到时间线的动态）"
        return {"items": items_out, "next": next_cursor, "notice": notice}

    def get_moment_raw(self, moment_id: str) -> dict[str, Any] | None:
        """Fetch a single Moment post (preserving `_cdn` metadata for media decryption)."""
        mid_s = str(moment_id or "").strip()
        if not mid_s or not mid_s.isdigit():
            return None
        sns_db = self.find_sns_db()
        if not sns_db:
            return None
        tl_table = self._find_timeline_table(sns_db)
        if not tl_table:
            return None

        target_u64 = tid_to_u64(mid_s)
        target_s64 = u64_to_signed64(target_u64)
        cands = (target_s64,) if target_s64 == target_u64 else (target_s64, target_u64)
        placeholders = ",".join("?" for _ in cands)
        try:
            rows = self.pool.query(
                sns_db,
                f'SELECT * FROM "{tl_table}" WHERE tid IN ({placeholders}) LIMIT 1',
                cands,
            )
        except Exception:
            rows = []

        if not rows:
            try:
                all_rows = self.pool.query(
                    sns_db,
                    f'SELECT * FROM "{tl_table}" ORDER BY (tid < 0) DESC, tid DESC LIMIT 300',
                )
            except Exception:
                all_rows = []
            for r in all_rows:
                if tid_to_u64(r.get("tid", 0)) == target_u64:
                    rows = [r]
                    break

        if not rows:
            return None
        parsed = self._parse_timeline_row(rows[0])
        if parsed is None:
            return None
        self._merge_table_interactions(sns_db, [parsed])
        return parsed

    def get_moment(self, moment_id: str) -> dict[str, Any] | None:
        raw = self.get_moment_raw(moment_id)
        return strip_internal_moment_fields(raw) if raw is not None else None

    def get_max_self_tid(self, self_wxid: str = "") -> int:
        """Return highest unsigned `uint64` `tid` authored by `self_wxid` (0 if none)."""
        me = (self_wxid or self.self_wxid).strip()
        if not me:
            return 0
        page = self.list_moments(author=me, limit=5, include_internal=True)
        max_u64 = 0
        for item in page.get("items") or ():
            u = tid_to_u64(item.get("id") or 0)
            if u > max_u64:
                max_u64 = u
        return max_u64

    def find_new_self_moment_after(self, after_tid: int, self_wxid: str = "") -> dict[str, Any] | None:
        """Return the newest self-authored Moment with `tid_u64 > after_tid`, if any."""
        me = (self_wxid or self.self_wxid).strip()
        if not me:
            return None
        page = self.list_moments(author=me, limit=5, include_internal=False)
        for item in page.get("items") or ():
            u = tid_to_u64(item.get("id") or 0)
            if u > int(after_tid):
                return item
        return None

    # ------------------------------------------------------------------
    # Notices & feed status
    # ------------------------------------------------------------------

    def _row_to_notice(self, row: dict[str, Any]) -> dict[str, Any] | None:
        del_flag = _int_val(row.get("del_flag", row.get("is_deleted", 0)))
        if del_flag > 0:
            return None
        local_id = _int_val(row.get("local_id", row.get("id", row.get("rowid", 0))))
        raw_feed = row.get("feed_id", row.get("sns_id", row.get("tid", 0)))
        feed_u64 = tid_to_u64(raw_feed)
        if feed_u64 <= 0:
            return None

        frm = str(row.get("from_username") or row.get("talker") or row.get("username") or "").strip()
        raw_from_nick = str(row.get("from_nickname") or row.get("nickname") or "").strip()
        if self._contact_name_fn is not None and frm:
            from_name = self._contact_name_fn(frm) or raw_from_nick or frm
        else:
            from_name = raw_from_nick or frm

        to_user = str(row.get("to_username") or row.get("reply_username") or "").strip()
        raw_content = decompress_wcdb_field(row.get("content"))
        if isinstance(raw_content, bytes):
            text = raw_content.decode("utf-8", errors="replace").strip()
        else:
            text = str(raw_content or "").strip()

        ntype = _int_val(row.get("type", 0))
        comment_id = _clean_meta_attr(row.get("comment_id"), row.get("svr_comment_id"))
        reply_comment_id = _clean_meta_attr(row.get("reply_comment_id"), row.get("ref_comment_id"))
        at_ts = _int_val(row.get("create_time", 0)) or sns_id_to_seconds(feed_u64)

        if text:
            is_reply = bool(reply_comment_id) or (
                bool(to_user)
                and bool(self.self_wxid)
                and to_user != frm
                and (to_user != self.self_wxid or bool(reply_comment_id))
            )
            if not reply_comment_id and to_user == self.self_wxid and ntype not in (3,):
                is_reply = False
            kind = "reply" if is_reply else "comment"
        elif ntype in (4, 7, 8):
            kind = "mention"
        else:
            kind = "like"

        is_read_col = row.get("is_read", row.get("read_flag", row.get("has_read")))
        if is_read_col is not None:
            unread = _int_val(is_read_col) == 0
        else:
            unread = True
        if self._notices_read_up_to > 0 and at_ts > 0 and at_ts <= self._notices_read_up_to:
            unread = False

        nid = f"snsn_{local_id}" if local_id > 0 else f"snsn_{feed_u64}_{frm}_{at_ts}_{kind}"
        out: dict[str, Any] = {
            "id": nid,
            "localId": local_id,
            "kind": kind,
            "momentId": str(feed_u64),
            "from": frm,
            "fromName": from_name,
            "text": text,
            "commentId": comment_id
            or (str(local_id) if kind in ("comment", "reply") and local_id > 0 else ""),
            "at": at_ts,
            "unread": unread,
            "relatedToMe": True,
        }
        if kind == "reply" and (to_user or reply_comment_id):
            out["replyTo"] = {"id": reply_comment_id, "user": to_user}
        return out

    def list_notices(
        self,
        *,
        unread: bool = False,
        before: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        cap = max(1, min(100, int(limit or 20)))
        sns_db = self.find_sns_db()
        if not sns_db:
            return {"items": [], "next": None}
        msg_table = self._find_message_table(sns_db)
        if not msg_table:
            return {"items": [], "next": None}

        cols = self._table_columns(sns_db, msg_table)
        id_col = "local_id" if "local_id" in cols else ("id" if "id" in cols else "rowid")
        before_lid: int | None = None
        if before:
            b_clean = str(before).strip()
            if b_clean.startswith("snsn_"):
                b_clean = b_clean[5:]
            if b_clean.isdigit():
                before_lid = int(b_clean, 10)

        where_sql = f'WHERE "{id_col}" < ?' if before_lid is not None else ""
        params = (before_lid,) if before_lid is not None else ()
        sql = f'SELECT *, {id_col} AS _sort_id FROM "{msg_table}" {where_sql} ORDER BY "{id_col}" DESC LIMIT 300'
        try:
            rows = self.pool.query(sns_db, sql, params)
        except Exception as exc:
            logger.debug("Failed querying notices from %s.%s: %s", sns_db, msg_table, exc)
            return {"items": [], "next": None}

        items: list[dict[str, Any]] = []
        has_more = False
        me = self.self_wxid
        for row in rows:
            notice = self._row_to_notice(row)
            if notice is None:
                continue
            if me and notice["from"] == me:
                continue
            if unread and not notice["unread"]:
                continue
            if len(items) >= cap:
                has_more = True
                break
            items.append(notice)

        next_cur = str(items[-1]["id"]) if (has_more and items) else None
        return {"items": items, "next": next_cur}

    def mark_notices_read(self, *, up_to: int | None = None) -> dict[str, Any]:
        unread_before = self.list_notices(unread=True, limit=100).get("items") or []
        now_ts = int(time.time())
        target = int(up_to) if (up_to is not None and int(up_to) > 0) else now_ts
        if unread_before:
            max_at = max(int(n.get("at") or 0) for n in unread_before)
            target = max(target, max_at)
        self._notices_read_up_to = max(self._notices_read_up_to, target)
        return {
            "ok": True,
            "updated": len(unread_before),
            "upTo": self._notices_read_up_to,
            "remoteSync": "local_only",
        }

    def mark_feed_read(self, *, up_to: int | None = None) -> dict[str, Any]:
        now_ts = int(time.time())
        target = int(up_to) if (up_to is not None and int(up_to) > 0) else now_ts
        self._feed_read_up_to = max(self._feed_read_up_to, target)
        return {"ok": True, "upTo": self._feed_read_up_to, "cleared": True}

    def get_status(self) -> dict[str, Any]:
        unread_items = self.list_notices(unread=True, limit=100).get("items") or []
        feed_page = self.list_moments(limit=5, include_internal=False)
        me = self.self_wxid
        latest_friend: dict[str, Any] | None = None
        for p in feed_page.get("items") or ():
            if not me or p.get("author") != me:
                latest_friend = p
                break

        feed_info: dict[str, Any] = {
            "hasUnread": False,
            "latestMomentId": "",
            "author": "",
            "createdAt": 0,
            "lastReadAt": self._feed_read_up_to,
        }
        if latest_friend is not None:
            c_at = int(latest_friend.get("createdAt") or 0)
            has_unread = self._feed_read_up_to > 0 and c_at > self._feed_read_up_to
            feed_info = {
                "hasUnread": has_unread,
                "latestMomentId": str(latest_friend.get("id") or ""),
                "author": str(latest_friend.get("author") or ""),
                "createdAt": c_at,
                "lastReadAt": self._feed_read_up_to,
            }

        return {
            "ok": True,
            "unreadNoticeCount": len(unread_items),
            "feed": feed_info,
        }

    # ------------------------------------------------------------------
    # Cover lookup (contact.db extra_buffer field 27 + sns.db + business/sns/bkg)
    # ------------------------------------------------------------------

    def _find_contact_db(self) -> str | None:
        dbs = self.pool.list_databases()
        for rel in dbs:
            if Path(rel).name.lower() == "contact.db":
                return rel
        for rel in dbs:
            name = Path(rel).name.lower()
            if "contact" in name and "openim" not in name and not name.endswith("fts.db"):
                return rel
        return None

    def _extract_cover_url_from_extra_buffer(self, extra_buffer: Any) -> str:
        """Extract Moments cover URL from WeChat 4.x `contact.extra_buffer` Protobuf field 27 (`SnsUserInfo`)."""
        if not isinstance(extra_buffer, (bytes, bytearray, memoryview)):
            return ""
        data = decompress_wcdb_field(extra_buffer)
        if not isinstance(data, (bytes, bytearray, memoryview)):
            return ""
        raw_bytes = bytes(data)

        try:
            pf = parse_protobuf_fields(raw_bytes)
            for val in pf.get(27, ()):
                if not isinstance(val, bytes):
                    continue
                try:
                    sub = parse_protobuf_fields(val)
                    for sub_val in sub.get(2, ()):
                        if isinstance(sub_val, bytes):
                            cand = sub_val.decode("utf-8", errors="ignore").strip()
                            if cand.startswith(("http://", "https://")) and is_allowed_sns_cdn_url(
                                cand, allow_test_hosts=self.allow_test_hosts
                            ):
                                return cand
                except ValueError:
                    cand = val.decode("utf-8", errors="ignore").strip()
                    if cand.startswith(("http://", "https://")) and is_allowed_sns_cdn_url(
                        cand, allow_test_hosts=self.allow_test_hosts
                    ):
                        return cand
        except ValueError:
            pass

        for s in extract_protobuf_strings(raw_bytes):
            st = s.strip()
            if (
                "mmsns" in st.lower()
                and st.startswith(("http://", "https://"))
                and is_allowed_sns_cdn_url(st, allow_test_hosts=self.allow_test_hosts)
            ):
                return st
        return ""

    def _lookup_contact_cover_url(self, target: str) -> str:
        if not target:
            return ""
        contact_db = self._find_contact_db()
        if not contact_db:
            return ""
        cols = self._table_columns(contact_db, "contact")
        if "extra_buffer" not in cols:
            return ""
        user_col = next((c for c in ("username", "user_name", "wxid") if c in cols), "")
        if not user_col:
            return ""
        try:
            rows = self.pool.query(
                contact_db,
                f'SELECT extra_buffer FROM contact WHERE "{user_col}" = ? LIMIT 1',
                (target,),
            )
        except Exception:
            return ""
        if not rows:
            return ""
        return self._extract_cover_url_from_extra_buffer(rows[0].get("extra_buffer"))

    def _read_local_bkg_cover(
        self,
        *,
        is_self: bool,
        expected_url: str = "",
    ) -> tuple[bytes, str] | None:
        """Read cached WeChat 4.x plaintext cover JPEG/WebP/WXGF from `business/sns/bkg/<hex2>/<hex30>`."""
        bkg_dir = self.pool.db_storage_dir.parent / "business" / "sns" / "bkg"
        if not bkg_dir.is_dir():
            return None

        if expected_url:
            variants = [expected_url]
            if expected_url.startswith("http://"):
                variants.append("https://" + expected_url[7:])
            elif expected_url.startswith("https://"):
                variants.append("http://" + expected_url[8:])
            for u in variants:
                h = hashlib.md5(u.encode("utf-8")).hexdigest()
                cand = bkg_dir / h[:2] / h[2:]
                if cand.is_file():
                    try:
                        raw = cand.read_bytes()
                    except OSError:
                        continue
                    mime = detect_sns_media_mime(raw[:32])
                    if mime and mime.startswith("image/"):
                        return raw, mime

        if not is_self:
            return None

        candidates: list[tuple[int, Path]] = []
        try:
            for item in bkg_dir.rglob("*"):
                if not item.is_file() or item.name.startswith("."):
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                if 128 <= st.st_size <= 20 * 1024 * 1024:
                    candidates.append((st.st_mtime_ns, item))
        except OSError:
            return None

        candidates.sort(key=lambda pair: pair[0], reverse=True)
        for _mtime_ns, path in candidates[:12]:
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            mime = detect_sns_media_mime(raw[:32])
            if mime and mime.startswith("image/"):
                return raw, mime
        return None

    async def fetch_cover(self, wxid: str = "") -> tuple[bytes, str, str] | None:
        """Read & decrypt personal/friend Moments cover from `contact.db`, `sns.db`, or `business/sns/bkg`."""
        raw_wxid = (wxid or "").strip()
        target = (raw_wxid or self.self_wxid).strip()
        acct_prefix = self.pool.db_storage_dir.parent.name.rsplit("_", 1)[0]
        is_self = bool(
            not raw_wxid
            or (self.self_wxid and target == self.self_wxid)
            or (acct_prefix and target == acct_prefix)
        )

        cover_url = ""
        cover_token = ""
        cover_key = ""

        # 1. WeChat 4.x `contact.db` -> `contact.extra_buffer` Protobuf field 27 (`SnsUserInfo`)
        if target:
            cover_url = await asyncio.to_thread(self._lookup_contact_cover_url, target)

        # 2. Legacy `sns.db` cover/config tables (`SnsConfigV20`, `SnsCover`, `SnsExt`, etc.)
        if not cover_url:
            sns_db = self.find_sns_db()
            if sns_db:
                tables = self._list_tables(sns_db)
                for tname in tables:
                    tl = tname.lower()
                    if not any(k in tl for k in ("cover", "ext", "config", "bg")):
                        continue
                    cols = self._table_columns(sns_db, tname)
                    user_col = next((c for c in ("user_name", "username", "wxid") if c in cols), "")
                    try:
                        if target and user_col:
                            rows = self.pool.query(
                                sns_db,
                                f'SELECT * FROM "{tname}" WHERE "{user_col}" = ? LIMIT 10',
                                (target,),
                            )
                        else:
                            rows = self.pool.query(sns_db, f'SELECT * FROM "{tname}" LIMIT 20')
                    except Exception:
                        continue
                    for row in rows:
                        kv_key = str(row.get("key") or row.get("cfg_key") or "").strip().lower()
                        if kv_key and any(
                            w in kv_key for w in ("bg_url", "cover_url", "sns_bg", "bgurl", "coverurl")
                        ):
                            for vcol in ("str_value", "value", "val"):
                                raw_v = row.get(vcol)
                                if raw_v and isinstance(raw_v, (bytes, bytearray, memoryview, str)):
                                    dec_v = decompress_wcdb_field(raw_v)
                                    s_val = (
                                        dec_v.decode("utf-8", errors="replace").strip()
                                        if isinstance(dec_v, bytes)
                                        else str(dec_v or "").strip()
                                    )
                                    if s_val.startswith(("http://", "https://")):
                                        cover_url = s_val
                                        break
                        for k, val in row.items():
                            kl = k.lower()
                            if (
                                any(w in kl for w in ("bg_url", "cover_url", "sns_bg", "bgurl", "coverurl"))
                                and val
                                and isinstance(val, (bytes, bytearray, memoryview, str))
                            ):
                                dec_v = decompress_wcdb_field(val)
                                s_val = (
                                    dec_v.decode("utf-8", errors="replace").strip()
                                    if isinstance(dec_v, bytes)
                                    else str(dec_v or "").strip()
                                )
                                if s_val.startswith(("http://", "https://")):
                                    cover_url = s_val
                            elif "token" in kl and val:
                                cover_token = _clean_meta_attr(val) or cover_token
                            elif kl not in ("key", "cfg_key") and "key" in kl and val:
                                cand_k = _clean_meta_attr(val)
                                if cand_k.isdigit():
                                    cover_key = cand_k
                        if cover_url:
                            break
                    if cover_url:
                        break

        if cover_url:
            local_hit = await asyncio.to_thread(
                self._read_local_bkg_cover,
                is_self=False,
                expected_url=cover_url,
            )
            if local_hit is not None:
                raw, mime = local_hit
                rev = hashlib.sha256(raw).hexdigest()[:12]
                return raw, mime, rev
            try:
                raw, mime = await self._download_and_decrypt_cdn(
                    raw_url=cover_url,
                    token=cover_token,
                    key=cover_key,
                    is_video=False,
                    variant="full",
                    encrypted_hint=bool(cover_key),
                )
            except SnsError:
                raw, mime = await self._download_and_decrypt_cdn(
                    raw_url=cover_url,
                    token=cover_token,
                    key=cover_key,
                    is_video=False,
                    variant="thumb",
                    encrypted_hint=bool(cover_key),
                )
            rev = hashlib.sha256(raw).hexdigest()[:12]
            return raw, mime, rev

        # 3. Self cover local cache under `business/sns/bkg/<hex2>/<hex30>`
        if is_self:
            local_self = await asyncio.to_thread(self._read_local_bkg_cover, is_self=True)
            if local_self is not None:
                raw, mime = local_self
                rev = hashlib.sha256(raw).hexdigest()[:12]
                return raw, mime, rev

        return None

    # ------------------------------------------------------------------
    # Moments media CDN streaming download + ISAAC-64 decryption + bounded disk cache
    # ------------------------------------------------------------------

    def _get_cached_disk_media(self, cache_key: str) -> tuple[Path, str] | None:
        hit = self._media_index.get(cache_key)
        if hit is None:
            return None
        path, mime, size = hit
        if not path.is_file():
            self._media_index.pop(cache_key, None)
            self._media_cache_bytes = max(0, self._media_cache_bytes - size)
            return None
        self._media_index.move_to_end(cache_key)
        return path, mime

    def _evict_disk_cache(self) -> None:
        while (
            len(self._media_index) > self._max_cache_items
            or self._media_cache_bytes > self._max_cache_bytes
        ):
            _, (ev_path, _, ev_size) = self._media_index.popitem(last=False)
            self._media_cache_bytes = max(0, self._media_cache_bytes - ev_size)
            ev_path.unlink(missing_ok=True)

    def _commit_cached_file(self, cache_key: str, dec_tmp_path: Path, mime: str) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        ext = _MIME_TO_EXT.get(mime, ".bin")
        out_path = self.cache_dir / f"{cache_key}{ext}"
        dec_tmp_path.replace(out_path)

        if prev := self._media_index.pop(cache_key, None):
            self._media_cache_bytes = max(0, self._media_cache_bytes - prev[2])
            if prev[0] != out_path:
                prev[0].unlink(missing_ok=True)

        size = out_path.stat().st_size
        self._media_index[cache_key] = (out_path, mime, size)
        self._media_cache_bytes += size
        self._evict_disk_cache()
        return out_path

    def _put_cached_disk_media(self, cache_key: str, raw: bytes, mime: str) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.cache_dir / f".{cache_key}.{secrets.token_hex(4)}.tmp"
        tmp_path.write_bytes(raw)
        return self._commit_cached_file(cache_key, tmp_path, mime)

    async def _download_cdn_to_temp_file(
        self,
        *,
        raw_url: str,
        token: str,
        is_video: bool,
        variant: str,
    ) -> tuple[Path, str]:
        """Stream a Moments CDN response chunk-by-chunk into a temp file in O(1) RAM."""
        if not raw_url:
            raise SnsError("moment_media_unavailable", "Moments media URL is empty", status_code=404)
        if not is_allowed_sns_cdn_url(raw_url, allow_test_hosts=self.allow_test_hosts):
            raise SnsError(
                "moments_media_source_not_allowed",
                f"Moments media host is not an allowed WeChat CDN: {urlsplit(raw_url).hostname!r}",
                status_code=403,
            )

        req_url = build_sns_media_url(
            raw_url,
            token=token,
            is_video=is_video,
            variant=variant,
        )
        headers: dict[str, str] = {
            "User-Agent": "MicroMessenger Client",
            "Accept": "*/*",
        }
        if is_video:
            headers["Accept-Encoding"] = "identity"
        host_low = (urlsplit(req_url).hostname or "").lower()
        if host_low.endswith(".video.qq.com") or host_low == "wxapp.tc.qq.com" or "finder" in host_low:
            headers["Referer"] = "https://channels.weixin.qq.com/"

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        dl_tmp = self.cache_dir / f".dl.{secrets.token_hex(8)}.tmp"
        client = self._get_http_client()
        x_enc = ""
        try:
            if callable(getattr(client, "stream", None)):
                async with client.stream("GET", req_url, headers=headers) as resp:
                    status_code = int(resp.status_code)
                    if status_code in (401, 403, 410):
                        raise SnsError("media_expired", f"CDN returned HTTP {status_code}", status_code=404)
                    if status_code == 404:
                        raise SnsError("moment_media_unavailable", "CDN returned HTTP 404", status_code=404)
                    if status_code >= 400:
                        raise SnsError(
                            "moments_media_download_failed",
                            f"CDN returned HTTP {status_code}",
                            status_code=502,
                        )
                    cl_hdr = (resp.headers.get("content-length") or "").strip()
                    if cl_hdr.isdigit() and int(cl_hdr) > _SNS_MEDIA_MAX_BYTES:
                        raise SnsError("moments_media_too_large", "Moments media exceeds size limit", status_code=413)

                    x_enc = (resp.headers.get("x-enc") or resp.headers.get("x-encflag") or "").strip()
                    written = 0
                    fh = dl_tmp.open("wb")
                    try:
                        async for chunk in resp.aiter_bytes(65536):
                            if not chunk:
                                continue
                            written += len(chunk)
                            if written > _SNS_MEDIA_MAX_BYTES:
                                raise SnsError(
                                    "moments_media_too_large",
                                    "Moments media exceeds size limit",
                                    status_code=413,
                                )
                            await asyncio.to_thread(fh.write, chunk)
                    finally:
                        await asyncio.to_thread(fh.close)
            else:
                async with client.get(req_url, headers=headers, allow_redirects=True) as resp:
                    status_code = int(resp.status)
                    if status_code in (401, 403, 410):
                        raise SnsError("media_expired", f"CDN returned HTTP {status_code}", status_code=404)
                    if status_code == 404:
                        raise SnsError("moment_media_unavailable", "CDN returned HTTP 404", status_code=404)
                    if status_code >= 400:
                        raise SnsError(
                            "moments_media_download_failed",
                            f"CDN returned HTTP {status_code}",
                            status_code=502,
                        )
                    cl_hdr = (resp.headers.get("content-length") or "").strip()
                    if cl_hdr.isdigit() and int(cl_hdr) > _SNS_MEDIA_MAX_BYTES:
                        raise SnsError("moments_media_too_large", "Moments media exceeds size limit", status_code=413)

                    x_enc = (resp.headers.get("x-enc") or resp.headers.get("x-encflag") or "").strip()
                    written = 0
                    fh = dl_tmp.open("wb")
                    try:
                        async for chunk in resp.content.iter_chunked(65536):
                            if not chunk:
                                continue
                            written += len(chunk)
                            if written > _SNS_MEDIA_MAX_BYTES:
                                raise SnsError(
                                    "moments_media_too_large",
                                    "Moments media exceeds size limit",
                                    status_code=413,
                                )
                            await asyncio.to_thread(fh.write, chunk)
                    finally:
                        await asyncio.to_thread(fh.close)
        except SnsError:
            dl_tmp.unlink(missing_ok=True)
            raise
        except Exception as exc:
            dl_tmp.unlink(missing_ok=True)
            if isinstance(exc, (aiohttp.ClientError, TimeoutError)) or type(exc).__module__.startswith("httpx"):
                raise SnsError("moments_media_download_failed", f"CDN request failed: {exc}", status_code=502) from exc
            raise

        return dl_tmp, x_enc

    async def _download_and_decrypt_cdn(
        self,
        *,
        raw_url: str,
        token: str,
        key: str,
        is_video: bool,
        variant: str,
        encrypted_hint: bool,
    ) -> tuple[bytes, str]:
        dl_tmp, x_enc = await self._download_cdn_to_temp_file(
            raw_url=raw_url,
            token=token,
            is_video=is_video,
            variant=variant,
        )
        dec_tmp = self.cache_dir / f".dec.{secrets.token_hex(8)}.tmp"
        is_enc = encrypted_hint or (x_enc == "1")
        try:
            mime = await asyncio.to_thread(
                decrypt_sns_media_file,
                dl_tmp,
                dec_tmp,
                key=key,
                is_video=is_video,
                encrypted_hint=is_enc,
            )
            raw = await asyncio.to_thread(dec_tmp.read_bytes)
            return raw, mime
        finally:
            dl_tmp.unlink(missing_ok=True)
            dec_tmp.unlink(missing_ok=True)

    async def fetch_cdn_range_head(
        self,
        *,
        raw_url: str,
        token: str = "",
        is_video: bool = True,
        num_bytes: int = 512,
    ) -> bytes | None:
        """Fetch only the first `num_bytes` of a WeChat CDN URL (`Range: bytes=0-<N-1>`) for ISAAC-64 seed verification."""
        if not raw_url or num_bytes <= 0:
            return None
        if not is_allowed_sns_cdn_url(raw_url, allow_test_hosts=self.allow_test_hosts):
            return None
        req_url = build_sns_media_url(raw_url, token=token, is_video=is_video, variant="full")
        if not req_url:
            return None
        target = max(16, int(num_bytes))
        headers: dict[str, str] = {
            "User-Agent": "MicroMessenger Client",
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Range": f"bytes=0-{target - 1}",
        }
        host_low = (urlsplit(req_url).hostname or "").lower()
        if host_low.endswith(".video.qq.com") or host_low == "wxapp.tc.qq.com" or "finder" in host_low:
            headers["Referer"] = "https://channels.weixin.qq.com/"
        client = self._get_http_client()
        chunks: list[bytes] = []
        collected = 0
        try:
            if callable(getattr(client, "stream", None)):
                async with client.stream("GET", req_url, headers=headers) as resp:
                    if int(resp.status_code) not in (200, 206):
                        return None
                    async for chunk in resp.aiter_bytes(min(16384, target)):
                        if not chunk:
                            continue
                        need = target - collected
                        if len(chunk) >= need:
                            chunks.append(chunk[:need])
                            collected += need
                            break
                        chunks.append(chunk)
                        collected += len(chunk)
            else:
                async with client.get(req_url, headers=headers, allow_redirects=True) as resp:
                    if int(resp.status) not in (200, 206):
                        return None
                    async for chunk in resp.content.iter_chunked(min(16384, target)):
                        if not chunk:
                            continue
                        need = target - collected
                        if len(chunk) >= need:
                            chunks.append(chunk[:need])
                            collected += need
                            break
                        chunks.append(chunk)
                        collected += len(chunk)
        except Exception:
            return None
        return b"".join(chunks) if collected >= 16 else None

    async def resolve_cdn_media_file(
        self,
        *,
        cache_id: str,
        raw_url: str,
        token: str = "",
        key: str = "",
        is_video: bool = False,
        variant: str = "full",
        encrypted_hint: bool = False,
        key_provider: Callable[[bytes], Awaitable[str | bytes | ResolvedCdnMediaOverride | None]] | None = None,
    ) -> tuple[Path, str]:
        """Download, ISAAC-64-decrypt, and disk-cache a WeChat CDN media file `(file_path, mime)`."""
        norm_var = "thumb" if variant == "thumb" else "full"
        cache_key = normalize_sns_cache_key(f"{cache_id}:{raw_url}", norm_var)
        if cached := self._get_cached_disk_media(cache_key):
            return cached

        lock = self._media_locks.get(cache_key)
        if lock is None:
            lock = asyncio.Lock()
            self._media_locks[cache_key] = lock

        try:
            async with lock:
                if cached := self._get_cached_disk_media(cache_key):
                    return cached
                dl_tmp: Path | None = None
                x_enc = ""
                initial_dl_err: SnsError | None = None
                try:
                    dl_tmp, x_enc = await self._download_cdn_to_temp_file(
                        raw_url=raw_url,
                        token=token,
                        is_video=is_video,
                        variant=norm_var,
                    )
                except SnsError as exc:
                    if key_provider is None:
                        raise
                    initial_dl_err = exc

                dec_tmp = self.cache_dir / f".{cache_key}.{secrets.token_hex(4)}.tmp"
                is_enc = encrypted_hint or (x_enc == "1")
                try:
                    effective_key = key
                    recovered_raw_ks: bytes | None = None
                    if dl_tmp is None:
                        assert key_provider is not None
                        recovered = await key_provider(b"")
                        if isinstance(recovered, ResolvedCdnMediaOverride) and recovered.raw_url:
                            dl_tmp, x_enc = await self._download_cdn_to_temp_file(
                                raw_url=recovered.raw_url,
                                token=recovered.token,
                                is_video=is_video,
                                variant=norm_var,
                            )
                            effective_key = recovered.key
                            recovered_raw_ks = recovered.raw_keystream
                            is_enc = bool(effective_key or recovered_raw_ks) or (x_enc == "1")
                        else:
                            assert initial_dl_err is not None
                            raise initial_dl_err
                    elif parse_isaac64_seed_u64(effective_key) is None and key_provider is not None:
                        with dl_tmp.open("rb") as fh:
                            head_probe = fh.read(256)
                        if head_probe and (is_enc or detect_sns_media_mime(head_probe[:32]) is None):
                            recovered = await key_provider(head_probe)
                            if isinstance(recovered, ResolvedCdnMediaOverride) and recovered.raw_url:
                                dl_tmp.unlink(missing_ok=True)
                                dl_tmp = None
                                dl_tmp, x_enc = await self._download_cdn_to_temp_file(
                                    raw_url=recovered.raw_url,
                                    token=recovered.token,
                                    is_video=is_video,
                                    variant=norm_var,
                                )
                                effective_key = recovered.key
                                recovered_raw_ks = recovered.raw_keystream
                                is_enc = bool(effective_key or recovered_raw_ks) or (x_enc == "1")
                            elif isinstance(recovered, bytes) and recovered:
                                recovered_raw_ks = recovered
                                is_enc = True
                            elif isinstance(recovered, str) and recovered:
                                effective_key = recovered
                                is_enc = True
                    assert dl_tmp is not None
                    mime = await asyncio.to_thread(
                        decrypt_sns_media_file,
                        dl_tmp,
                        dec_tmp,
                        key=effective_key,
                        raw_keystream=recovered_raw_ks,
                        is_video=is_video,
                        encrypted_hint=is_enc,
                    )
                    path = self._commit_cached_file(cache_key, dec_tmp, mime)
                    return path, mime
                finally:
                    if dl_tmp is not None:
                        dl_tmp.unlink(missing_ok=True)
                    dec_tmp.unlink(missing_ok=True)
        finally:
            if not lock.locked():
                self._media_locks.pop(cache_key, None)

    async def resolve_moment_media_file(
        self,
        moment_id: str,
        index: int,
        *,
        variant: str = "full",
    ) -> tuple[Path, str]:
        """Resolve, download, ISAAC-64-decrypt, and disk-cache a Moments media item `(file_path, mime)`."""
        norm_var = "thumb" if variant == "thumb" else "full"
        post = self.get_moment_raw(moment_id)
        if post is None:
            raise SnsError("moment_not_found", f"Moment {moment_id!r} not found", status_code=404)

        media_list = post.get("media") or []
        target_item: dict[str, Any] | None = None
        for item in media_list:
            if isinstance(item, dict) and int(item.get("index", -1)) == int(index):
                target_item = item
                break
        if target_item is None:
            raise SnsError(
                "moment_media_unavailable",
                f"Media index {index} not found on Moment {moment_id!r}",
                status_code=404,
            )
        if norm_var == "full" and target_item.get("full") is False:
            raise SnsError(
                "moment_media_full_not_offered",
                "Share card offers thumbnail only",
                status_code=404,
            )

        cdn = target_item.get("_cdn") or {}
        if norm_var == "thumb":
            raw_url = str(cdn.get("thumb_url") or cdn.get("full_url") or "")
            token = str(cdn.get("thumb_token") or cdn.get("full_token") or "")
            key = str(cdn.get("thumb_key") or cdn.get("full_key") or "")
            is_video = _is_video_cdn_url(raw_url)
            enc_hint = bool(cdn.get("thumb_enc"))
        else:
            raw_url = str(cdn.get("full_url") or "")
            token = str(cdn.get("full_token") or "")
            key = str(cdn.get("full_key") or "")
            is_video = bool(cdn.get("is_video"))
            enc_hint = bool(cdn.get("full_enc"))

        key_provider: Callable[[bytes], Awaitable[str | bytes | ResolvedCdnMediaOverride | None]] | None = None
        is_channels = bool(cdn.get("is_channels")) or str(post.get("kind") or "") == "channels"
        if is_channels and is_video and callable(self._channels_key_provider_factory):
            share_obj = post.get("share") if isinstance(post.get("share"), dict) else {}
            key_provider = self._channels_key_provider_factory(
                {
                    "moment_id": str(moment_id),
                    "index": int(index),
                    "variant": norm_var,
                    "author": str(post.get("author") or ""),
                    "author_name": str(post.get("authorName") or ""),
                    "post_text": str(post.get("text") or ""),
                    "raw_url": raw_url,
                    "token": token,
                    "key": key,
                    "is_video": is_video,
                    "object_id": str(cdn.get("object_id") or share_obj.get("itemId") or ""),
                    "object_nonce_id": str(cdn.get("object_nonce_id") or ""),
                    "md5": str(cdn.get("md5") or ""),
                    "file_size": int(cdn.get("file_size") or 0),
                    "title": str(cdn.get("title") or share_obj.get("title") or ""),
                    "channels_author": str(cdn.get("author") or share_obj.get("source") or ""),
                    "width": int(cdn.get("width") or target_item.get("width") or 0),
                    "height": int(cdn.get("height") or target_item.get("height") or 0),
                    "duration_sec": float(cdn.get("duration_sec") or target_item.get("durationSeconds") or 0.0),
                }
            )

        return await self.resolve_cdn_media_file(
            cache_id=f"{moment_id}:{index}",
            raw_url=raw_url,
            token=token,
            key=key,
            is_video=is_video,
            variant=norm_var,
            encrypted_hint=enc_hint,
            key_provider=key_provider,
        )

    # ------------------------------------------------------------------
    # Composer upload staging (`POST /v1/moments/uploads` -> `publish_moment`)
    # ------------------------------------------------------------------

    def prune_uploads(self) -> None:
        now = time.monotonic()
        for uid, rec in list(self._uploads.items()):
            if now - float(rec.get("created_at") or 0.0) > _SNS_UPLOAD_TTL_SEC:
                self.consume_upload(uid, delete_file=True)
        while len(self._uploads) > _SNS_UPLOAD_MAX_ITEMS:
            oldest_uid = next(iter(self._uploads))
            self.consume_upload(oldest_uid, delete_file=True)

    def stage_upload(
        self,
        data_or_path: bytes | Path,
        *,
        filename: str,
        kind: str = "image",
        mime: str = "",
    ) -> dict[str, Any]:
        """Persist an uploaded photo or video for upcoming `create_post` UI submission."""
        self.prune_uploads()
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        uid = f"mup_{secrets.token_hex(10)}"
        safe_name = re.sub(r"[^\w\u4e00-\u9fff._-]+", "_", Path(filename or "upload.bin").name).strip("._")
        if not safe_name:
            safe_name = "video.mp4" if kind == "video" else "photo.jpg"
        slot_dir = self.uploads_dir / uid
        slot_dir.mkdir(parents=True, exist_ok=True)
        dest = slot_dir / safe_name
        if isinstance(data_or_path, Path):
            shutil.copyfile(data_or_path, dest)
        else:
            dest.write_bytes(data_or_path)
        size = dest.stat().st_size
        rec = {
            "id": uid,
            "path": dest,
            "slot_dir": slot_dir,
            "filename": safe_name,
            "kind": kind,
            "mime": mime,
            "size": size,
            "created_at": time.monotonic(),
        }
        self._uploads[uid] = rec
        return {"id": uid, "kind": kind, "filename": safe_name, "size": size}

    def get_upload(self, upload_id: str) -> dict[str, Any] | None:
        self.prune_uploads()
        rec = self._uploads.get(str(upload_id or "").strip())
        if rec is None:
            return None
        path = rec.get("path")
        if not isinstance(path, Path) or not path.is_file():
            self._uploads.pop(str(upload_id), None)
            return None
        return rec

    def consume_upload(self, upload_id: str, *, delete_file: bool = True) -> None:
        rec = self._uploads.pop(str(upload_id or "").strip(), None)
        if rec is not None and delete_file:
            slot_dir = rec.get("slot_dir")
            if isinstance(slot_dir, Path):
                shutil.rmtree(slot_dir, ignore_errors=True)
