"""Message inspection, index-friendly lookups, bounded viewport offsets, and unified async polling."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, TypeVar

from wechat_box.dat_decrypt import detect_media_mime
from wechat_box.parser import parse_wcdb_message
from wechat_box.sqlcipher_pool import decompress_wcdb_field
from wechat_box.watcher.media_locator import (
    evaluate_landed_media_quality,
    is_likely_incomplete_stream_write,
)

if TYPE_CHECKING:
    from wechat_box.watcher.core import DBWatcher

_T = TypeVar("_T")
_VIEWPORT_OFFSET_LIMIT = 25
_TZ_CST = timezone(timedelta(hours=8))
_SRC_FULL_DT_RE = re.compile(
    r"^\s*(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})\s*日?"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?\s*$"
)
_SRC_MD_DT_RE = re.compile(
    r"^\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})\s*日?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$"
)
_SRC_HM_ONLY_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")
_STICKER_TEXT_PLACEHOLDERS = frozenset({"[动画表情]", "[sticker]", "[animated sticker]", "[表情]"})
_HISTORY_TITLE_ZH_PAIR_RE = re.compile(r"^(.+?)和(.+?)的聊天记录$")
_HISTORY_TITLE_ZH_SINGLE_RE = re.compile(r"^(.+?)的聊天记录$")
_HISTORY_TITLE_EN_PAIR_RE = re.compile(r"^Chat History for (.+?) and (.+?)$", re.IGNORECASE)
_HISTORY_TITLE_EN_SINGLE_RE = re.compile(r"^Chat History for (.+?)$", re.IGNORECASE)


def _parse_history_source_time_window(
    timestamp: int,
    raw_time: str,
    *,
    anchor_ts: int = 0,
) -> tuple[int, int, int] | None:
    """Return `(ts_lo, ts_hi, target_ts)` in Unix seconds for `<srcMsgCreateTime>` or `<sourcetime>`."""
    if 946_684_800 <= int(timestamp or 0) < 4_102_444_800:
        ts = int(timestamp)
        return ts - 15, ts + 15, ts

    s = (raw_time or "").strip()
    if not s:
        return None

    if m := _SRC_FULL_DT_RE.match(s):
        has_sec = m.group(6) is not None
        try:
            dt = datetime(
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3)),
                int(m.group(4) or 0),
                int(m.group(5) or 0),
                int(m.group(6) or 0),
                tzinfo=_TZ_CST,
            )
        except ValueError:
            return None
        base = int(dt.timestamp())
        return (base - 15, base + 15, base) if has_sec else (base - 15, base + 75, base + 30)

    if m := _SRC_MD_DT_RE.match(s):
        has_sec = m.group(5) is not None
        year = (
            datetime.fromtimestamp(anchor_ts, tz=_TZ_CST).year
            if anchor_ts >= 946_684_800
            else datetime.now(tz=_TZ_CST).year
        )
        try:
            dt = datetime(
                year,
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3)),
                int(m.group(4)),
                int(m.group(5) or 0),
                tzinfo=_TZ_CST,
            )
        except ValueError:
            return None
        base = int(dt.timestamp())
        return (base - 15, base + 15, base) if has_sec else (base - 15, base + 75, base + 30)

    if anchor_ts >= 946_684_800 and (m := _SRC_HM_ONLY_RE.match(s)):
        has_sec = m.group(3) is not None
        anchor_dt = datetime.fromtimestamp(anchor_ts, tz=_TZ_CST)
        try:
            dt = datetime(
                anchor_dt.year,
                anchor_dt.month,
                anchor_dt.day,
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3) or 0),
                tzinfo=_TZ_CST,
            )
        except ValueError:
            return None
        base = int(dt.timestamp())
        return (base - 15, base + 15, base) if has_sec else (base - 15, base + 75, base + 30)

    return None


def _is_int_string(val: str) -> bool:
    if not val:
        return False
    if val[0] == "-":
        return len(val) > 1 and val[1:].isdigit()
    return val.isdigit()


class MessageInspector:
    """Message row inspector and unified `_poll_until` waiter engine for `DBWatcher`."""

    def __init__(self, watcher: DBWatcher) -> None:
        self._w = watcher
        self._thread_table_cache: dict[str, tuple[str, str]] = {}

    def clear_caches(self) -> None:
        self._thread_table_cache.clear()

    # ------------------------------------------------------------------
    # Unified async poller replacing 8 duplicated `wait_for_*` loops
    # ------------------------------------------------------------------

    async def poll_until(
        self,
        probe_fn: Callable[[], _T | None],
        *,
        timeout: float,
        poll_interval: float | None = 0.05,
        use_media_backoff: bool = False,
        is_complete: Callable[[_T], bool] | None = None,
        on_timeout_return: Callable[[_T | None], _T | None] | None = None,
    ) -> _T | None:
        """Wait on `_wal_waiters` (with fast `50ms` default poll or optional media backoff) until `probe_fn` succeeds."""
        last_val = await asyncio.to_thread(probe_fn)
        if last_val is not None and (is_complete is None or is_complete(last_val)):
            return last_val

        deadline = time.monotonic() + max(0.0, float(timeout))
        backoff_seq: Sequence[float] | None = self._w.wait_backoff_s if use_media_backoff else None
        step_idx = 0

        while True:
            waiter = asyncio.Event()
            self._w._wal_waiters.append(waiter)
            try:
                last_val = await asyncio.to_thread(probe_fn)
                if last_val is not None and (is_complete is None or is_complete(last_val)):
                    return last_val
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if on_timeout_return is not None:
                        return await asyncio.to_thread(on_timeout_return, last_val)
                    return last_val if is_complete is not None else None
                if backoff_seq:
                    interval = float(backoff_seq[min(step_idx, len(backoff_seq) - 1)])
                    step_idx += 1
                elif poll_interval is not None:
                    interval = float(poll_interval)
                else:
                    interval = self._w.poll_interval
                wait_s = min(max(0.005, interval), remaining)
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=wait_s)
                except TimeoutError:
                    pass
            finally:
                try:
                    self._w._wal_waiters.remove(waiter)
                except ValueError:
                    pass

    # ------------------------------------------------------------------
    # Table / row lookup helpers (index-friendly, zero CAST on columns)
    # ------------------------------------------------------------------

    def find_thread_table(self, thread_id: str) -> tuple[str, str] | None:
        cached = self._thread_table_cache.get(thread_id)
        if cached is not None:
            return cached
        expected_table = f"msg_{hashlib.md5(thread_id.encode('utf-8')).hexdigest().lower()}"
        for db_rel in self._w._list_message_dbs():
            try:
                rows = self._w.pool.query(
                    db_rel,
                    "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) = ?",
                    (expected_table,),
                )
                if rows:
                    found = (db_rel, str(rows[0]["name"]))
                    self._thread_table_cache[thread_id] = found
                    return found
            except Exception:
                continue
        return None

    def _query_row_by_uid_or_svr(
        self,
        db_rel: str,
        table_name: str,
        cols: set[str],
        *,
        target_local_id: int,
        clean_svr: str,
    ) -> dict[str, Any] | None:
        if target_local_id > 0:
            rows = self._w.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                (target_local_id,),
            )
            if rows:
                return dict(rows[0])
        if clean_svr:
            svr_col = next((c for c in ("server_id", "svr_id", "MsgSvrID") if c in cols), None)
            if svr_col is not None:
                # Bind typed signed64 / string candidates directly without wrapping column in `CAST(...)`
                # so SQLite can utilize indexes on `server_id` / `svr_id` / `MsgSvrID` without int64 overflow.
                cands = self._w._build_svr_id_sql_candidates(clean_svr)
                if cands:
                    ph = ", ".join("?" for _ in cands)
                    rows = self._w.pool.query(
                        db_rel,
                        f'SELECT * FROM "{table_name}" WHERE "{svr_col}" IN ({ph}) ORDER BY local_id DESC LIMIT 1',
                        tuple(cands),
                    )
                    if rows:
                        return dict(rows[0])
        return None

    def is_row_outbound(
        self,
        row: dict[str, Any],
        cols: set[str],
        name_map: dict[str, str],
    ) -> bool:
        if "is_sender" in cols and row.get("is_sender") is not None:
            return bool(int(row["is_sender"]))
        if "IsSender" in cols and row.get("IsSender") is not None:
            return bool(int(row["IsSender"]))
        if self._w.self_wxid and row.get("real_sender_id") is not None:
            return name_map.get(f"id:{row['real_sender_id']}", "") == self._w.self_wxid
        return False

    def _compute_viewport_offsets(
        self,
        db_rel: str,
        table_name: str,
        cols: set[str],
        name_map: dict[str, str],
        local_id: int,
        *,
        match_outbound: bool,
        max_offset: int = _VIEWPORT_OFFSET_LIMIT,
    ) -> tuple[int, int]:
        """Compute bounded `(matching_side_offset, total_offset)` without fetching BLOB columns."""
        type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
        select_cols = ["local_id"]
        if type_col:
            select_cols.append(f'"{type_col}"')
        for c in ("is_sender", "IsSender", "real_sender_id"):
            if c in cols:
                select_cols.append(f'"{c}"')
        col_sql = ", ".join(select_cols)

        side_offset = 0
        total_offset = 0
        eff_limit = max(1, int(max_offset or _VIEWPORT_OFFSET_LIMIT))
        non_sys_sql = f' AND ("{type_col}" & 4294967295) NOT IN (10000, 10002)' if type_col else ""
        try:
            later_rows = self._w.pool.query(
                db_rel,
                f'SELECT {col_sql} FROM "{table_name}" WHERE local_id > ?{non_sys_sql} ORDER BY local_id ASC LIMIT ?',
                (int(local_id), eff_limit),
            )
            for lrow in later_rows:
                raw_t = int(lrow.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0
                if raw_t in (10000, 10002):
                    continue
                total_offset += 1
                if self.is_row_outbound(lrow, cols, name_map) == match_outbound:
                    side_offset += 1
        except Exception:
            pass
        return side_offset, total_offset

    # ------------------------------------------------------------------
    # Synchronous inspection queries
    # ------------------------------------------------------------------

    def get_max_local_id(self, thread_id: str) -> int:
        found = self.find_thread_table(thread_id)
        if found is None:
            return 0
        db_rel, table_name = found
        try:
            rows = self._w.pool.query(
                db_rel,
                f'SELECT COALESCE(MAX(local_id), 0) AS max_id FROM "{table_name}"',
            )
            return int(rows[0]["max_id"]) if rows else 0
        except Exception:
            return 0

    def query_outbound_list_after(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        found = self.find_thread_table(thread_id)
        if found is None:
            return []
        db_rel, table_name = found
        try:
            cols = self._w._table_columns(db_rel, table_name)
            rows = self._w.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                (int(after_local_id),),
            )
        except Exception:
            return []

        name_map = self._w._get_name2id_map(db_rel)
        out: list[dict[str, Any]] = []
        for row in rows:
            if not self.is_row_outbound(row, cols, name_map):
                if (
                    self._w.self_wxid
                    and row.get("real_sender_id") is not None
                    and f"id:{row['real_sender_id']}" not in name_map
                ):
                    name_map = self._w._load_name2id_map(db_rel)
                    if not self.is_row_outbound(row, cols, name_map):
                        continue
                else:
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

    def query_outbound_server_id(self, thread_id: str, local_id: int) -> str | None:
        """Inspect a single outbound message row's `server_id` without reading BLOB columns.

        Returns:
        - Non-empty string != `"0"`: server accepted the message (upload finished).
        - `"0"`: row exists and is still uploading / pending server acknowledgement.
        - `""`: table or DB transiently unavailable (caller should keep waiting).
        - `None`: table exists and the row no longer exists (deleted/cancelled).
        """
        found = self.find_thread_table(thread_id)
        if found is None:
            return ""
        db_rel, table_name = found
        try:
            cols = self._w._table_columns(db_rel, table_name)
            svr_col = next((c for c in ("server_id", "svr_id", "MsgSvrID") if c in cols), None)
            if svr_col is None:
                rows = self._w.pool.query(
                    db_rel,
                    f'SELECT local_id FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                    (int(local_id),),
                )
                return "0" if rows else None
            rows = self._w.pool.query(
                db_rel,
                f'SELECT "{svr_col}" AS svr_id FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                (int(local_id),),
            )
        except Exception:
            return ""
        if not rows:
            return None
        raw = rows[0].get("svr_id")
        if raw is None:
            return "0"
        s = str(raw).strip()
        return s if s else "0"

    def query_payment_claim_after(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        kind: str,
    ) -> dict[str, Any] | None:
        found = self.find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found
        try:
            rows = self._w.pool.query(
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
                self_wxid=self._w.self_wxid,
                sender_name_resolver=self._w._resolve_sender_name,
            )
            data = parsed.get("data") or {}
            msg_type = str(data.get("msg_type") or "")
            text = str(data.get("text") or "")
            payment = data.get("payment") if isinstance(data.get("payment"), dict) else {}

            matched = False
            text_low = text.lower()
            if norm_kind == "transfer":
                if payment.get("paysubtype") == 3 or any(
                    k in text_low
                    for k in ("已收款", "已接收", "你已收款", "received", "accepted", "confirmed receipt")
                ):
                    matched = True
            elif norm_kind == "red_packet":
                if msg_type == "system" and any(
                    k in text_low for k in ("领取了", "红包", "claimed", "opened", "red packet")
                ):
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

    def inspect_revocable_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        now_ts: float | int | None = None,
        max_offset: int = _VIEWPORT_OFFSET_LIMIT,
    ) -> dict[str, Any] | None:
        found = self.find_thread_table(thread_id)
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
            cols = self._w._table_columns(db_rel, table_name)
            target_row = self._query_row_by_uid_or_svr(
                db_rel,
                table_name,
                cols,
                target_local_id=target_local_id,
                clean_svr=clean_svr,
            )
        except Exception:
            return None

        if target_row is None:
            return None

        name_map = self._w._get_name2id_map(db_rel)
        parsed = parse_wcdb_message(
            dict(target_row),
            thread_id,
            self_wxid=self._w.self_wxid,
            sender_name_resolver=self._w._resolve_sender_name,
        )
        event_type = str(parsed.get("event_type") or "")
        data = parsed.get("data") or {}
        local_id = int(target_row["local_id"])
        resolved_svr = str(data.get("svr_id") or clean_svr or "")
        msg_type = str(data.get("msg_type") or "unknown")
        is_outbound = self.is_row_outbound(target_row, cols, name_map) or bool(data.get("is_sender"))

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
        window_sec = 10800.0 if msg_type == "file" else 120.0
        if create_time > 0 and (now_sec - create_time) > window_sec:
            return {
                "eligible": False,
                "reason": "expired",
                "local_id": local_id,
                "svr_id": resolved_svr,
                "msg_type": msg_type,
            }

        outbound_offset, total_offset = self._compute_viewport_offsets(
            db_rel,
            table_name,
            cols,
            name_map,
            local_id,
            match_outbound=True,
            max_offset=max_offset,
        )

        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        ch = data.get("channels") if isinstance(data.get("channels"), dict) else {}
        sender_id_str = str(data.get("sender_id") or self._w.self_wxid or "")
        sender_name_str = str(data.get("sender_name") or self._w.self_nickname or "")
        sender_aliases: list[str] = []
        for cand_name in (sender_name_str, self._w.self_nickname):
            cn = str(cand_name or "").strip()
            if cn and cn not in sender_aliases:
                sender_aliases.append(cn)
        contacts_repo = getattr(self._w, "_contacts", None)
        contacts_cache = getattr(contacts_repo, "contacts_cache", None) if contacts_repo is not None else None
        if sender_id_str and isinstance(contacts_cache, dict):
            c_info = contacts_cache.get(sender_id_str)
            if isinstance(c_info, dict):
                for ck in ("remark", "nickname", "alias"):
                    cv = str(c_info.get(ck) or "").strip()
                    if cv and cv not in sender_aliases:
                        sender_aliases.append(cv)

        out_meta: dict[str, Any] = {
            "eligible": True,
            "reason": "",
            "local_id": local_id,
            "svr_id": resolved_svr,
            "msg_uid": f"{thread_id}:{local_id}",
            "msg_type": msg_type,
            "is_outbound": True,
            "sender_id": sender_id_str,
            "sender_name": sender_name_str,
            "sender_aliases": sender_aliases,
            "text": str(data.get("text") or ""),
            "filename": str(media.get("filename") or ""),
            "outbound_offset": outbound_offset,
            "side_offset": outbound_offset,
            "total_offset": total_offset,
        }
        if ch:
            out_meta["channels_title"] = str(ch.get("title") or "")
            out_meta["channels_author"] = str(ch.get("author") or ch.get("host") or "")
        return out_meta

    def query_revoke_confirm(
        self,
        thread_id: str,
        target_local_id: int,
        after_local_id: int,
        *,
        svr_id: str = "",
    ) -> dict[str, Any] | None:
        found = self.find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found
        clean_svr = (svr_id or "").strip()

        try:
            if target_local_id > 0:
                t_rows = self._w.pool.query(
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
                    self_wxid=self._w.self_wxid,
                    sender_name_resolver=self._w._resolve_sender_name,
                )
                ev_t = str(parsed_t.get("event_type") or "")
                dt_t = parsed_t.get("data") or {}
                txt_t = str(dt_t.get("text") or dt_t.get("replace_text") or "").lower()
                if ev_t == "message.revoked" or (
                    raw_type in (10000, 10002) and any(k in txt_t for k in ("撤回", "recalled", "revoked"))
                ):
                    return {"confirmed": True, "local_id": target_local_id, "svr_id": clean_svr}

            new_rows = self._w.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC',
                (int(after_local_id),),
            )
            for nrow in new_rows:
                parsed_n = parse_wcdb_message(
                    dict(nrow),
                    thread_id,
                    self_wxid=self._w.self_wxid,
                    sender_name_resolver=self._w._resolve_sender_name,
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

    def get_message_item(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        media_msg_types: frozenset[str],
        force_refresh: bool = False,
    ) -> dict[str, Any] | None:
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid or (not clean_uid and not clean_svr):
            return None

        found = self.find_thread_table(clean_tid)
        if found is None:
            return None
        db_rel, table_name = found

        target_local_id = 0
        if clean_uid:
            tail = clean_uid.rsplit(":", 1)[-1].strip()
            if tail.isdigit():
                target_local_id = int(tail)

        try:
            cols = self._w._table_columns(db_rel, table_name)
            target_row = self._query_row_by_uid_or_svr(
                db_rel,
                table_name,
                cols,
                target_local_id=target_local_id,
                clean_svr=clean_svr,
            )
        except Exception:
            return None

        if target_row is None:
            return None

        if not self._w._contacts_cache:
            self._w.get_contacts()

        name_map = self._w._get_name2id_map(db_rel)
        enriched_row = dict(target_row)
        if not enriched_row.get("sender_id") and enriched_row.get("real_sender_id") is not None:
            rsid_key = f"id:{enriched_row['real_sender_id']}"
            mapped_sender = name_map.get(rsid_key, "")
            if not mapped_sender:
                name_map = self._w._load_name2id_map(db_rel)
                mapped_sender = name_map.get(rsid_key, "")
            if mapped_sender:
                enriched_row["sender_id"] = mapped_sender

        parsed = parse_wcdb_message(
            enriched_row,
            clean_tid,
            self_wxid=self._w.self_wxid,
            sender_name_resolver=self._w._resolve_sender_name,
        )
        data = dict(parsed.get("data") or {})
        media_hints = parsed.get("media_hints") or {}

        if data.get("msg_type") in media_msg_types:
            self._w._enrich_sticker_cdn_meta(data, media_hints)
            full_path, thumb_path = self._w._locate_media_files(
                data,
                media_hints,
                force_refresh=force_refresh,
            )
            media = dict(data.get("media") or {})
            msg_type = str(data.get("msg_type") or "")
            detected_mime = (
                self._w._sniff_media_mime(full_path)
                if (full_path is not None and msg_type == "image")
                else ""
            )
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
                    if not self._w._is_dat_file(full_path):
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
                self._w._enrich_sticker_cdn_meta(data, media_hints)
            self._w._record_media_index(data, full_path, thumb_path)
        elif data.get("msg_type") == "chat_history":
            self._w._contacts.enrich_chat_history_stickers(data.get("chat_history"))
            self.enrich_chat_history_stickers_from_wcdb(data)
            self.enrich_chat_history_links_from_wcdb(data)
            if media_hints.get("paths"):
                data["_packed_paths"] = list(media_hints["paths"])

        if isinstance(data.get("quote"), dict):
            self._w._enrich_quote_target_from_wcdb(db_rel, table_name, clean_tid, data)

        return data

    def _build_contact_name_index(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """Build fast in-memory `(friend_name_to_wxids, all_name_to_wxids)` lookup from cached contacts."""
        if not self._w._contacts_cache:
            self._w.get_contacts()
        friend_map: dict[str, list[str]] = {}
        all_map: dict[str, list[str]] = {}
        for cid, c in self._w._contacts_cache.items():
            if not cid or c.get("is_official_account"):
                continue
            is_grp = bool(c.get("is_group")) or cid.endswith(("@chatroom", "@im.chatroom"))
            names = {
                str(c.get("nickname") or "").strip(),
                str(c.get("remark") or "").strip(),
                str(c.get("alias") or "").strip(),
            }
            for nm in names:
                if not nm:
                    continue
                all_lst = all_map.setdefault(nm, [])
                if cid not in all_lst:
                    all_lst.append(cid)
                if not is_grp:
                    fr_lst = friend_map.setdefault(nm, [])
                    if cid not in fr_lst:
                        fr_lst.append(cid)
        return friend_map, all_map

    def _resolve_sender_wxid_cached(
        self,
        sender_name: str,
        friend_map: dict[str, list[str]],
    ) -> str:
        clean = (sender_name or "").strip()
        if not clean:
            return ""
        if self._w.self_wxid and (
            clean in ("我", self._w.self_nickname, self._w.self_wxid) or clean.lower() == "me"
        ):
            return self._w.self_wxid
        hits = friend_map.get(clean, [])
        if hits:
            return hits[0]
        if "@" in clean:
            stem = clean.rsplit("@", 1)[0].strip()
            if stem:
                shits = friend_map.get(stem, [])
                if shits:
                    return shits[0]
        return ""

    def collect_history_candidate_threads(
        self,
        thread_id: str,
        chat_history: dict[str, Any] | None,
        target: dict[str, Any] | None = None,
        *,
        contact_index: tuple[dict[str, list[str]], dict[str, list[str]]] | None = None,
    ) -> tuple[list[str], str]:
        """Collect ordered candidate WCDB threads for a `49/19` history sub-item and resolve `target`'s `sender_id`."""
        friend_map, all_map = contact_index if contact_index is not None else self._build_contact_name_index()
        self_wxid = (self._w.self_wxid or "").strip()

        resolved_sender_id = ""
        ordered: list[str] = []

        def _add_thread(raw_tid: str, *, allow_self: bool = False) -> None:
            ct = (raw_tid or "").strip()
            if not ct or ct in ordered:
                return
            if not allow_self and self_wxid and ct == self_wxid and ct != thread_id:
                return
            ordered.append(ct)

        if isinstance(target, dict):
            _add_thread(str(target.get("real_chat_id") or ""))
            t_sid = str(target.get("sender_id") or "").strip()
            if not t_sid:
                t_sid = self._resolve_sender_wxid_cached(str(target.get("sender") or ""), friend_map)
            resolved_sender_id = t_sid
            _add_thread(t_sid)
            _add_thread(str(target.get("to_id") or ""))

        if isinstance(chat_history, dict):
            title = str(chat_history.get("title") or "").strip()
            if title:
                title_names: list[str] = []
                for pat in (
                    _HISTORY_TITLE_ZH_PAIR_RE,
                    _HISTORY_TITLE_EN_PAIR_RE,
                    _HISTORY_TITLE_ZH_SINGLE_RE,
                    _HISTORY_TITLE_EN_SINGLE_RE,
                ):
                    m = pat.match(title)
                    if m:
                        title_names.extend(g.strip() for g in m.groups() if g and g.strip())
                        break
                for tn in title_names:
                    if self_wxid and (tn in ("我", self._w.self_nickname, self_wxid) or tn.lower() == "me"):
                        continue
                    for cid in all_map.get(tn, ()):
                        _add_thread(cid)

            def _walk_peers(nodes: Any) -> None:
                if not isinstance(nodes, list):
                    return
                for node in nodes:
                    if not isinstance(node, dict):
                        continue
                    _add_thread(str(node.get("real_chat_id") or ""))
                    _add_thread(str(node.get("sender_id") or ""))
                    _add_thread(str(node.get("to_id") or ""))
                    s_nm = str(node.get("sender") or "").strip()
                    if s_nm:
                        _add_thread(self._resolve_sender_wxid_cached(s_nm, friend_map))
                    nested = node.get("nested_items")
                    if isinstance(nested, list) and nested:
                        _walk_peers(nested)

            _walk_peers(chat_history.get("items"))

        _add_thread(thread_id, allow_self=True)
        return ordered, resolved_sender_id

    def find_sticker_by_md5(
        self,
        md5: str,
        *,
        candidate_threads: Sequence[str] = (),
        max_rows_per_table: int = 120,
        max_total_rows: int = 600,
    ) -> tuple[str, int] | None:
        """Search WCDB `local_type=47` (or `49/8`) rows for a sticker matching `md5`, prioritizing `candidate_threads`."""
        clean_md5 = (md5 or "").strip().lower()
        if not clean_md5:
            return None

        checked_tables: set[tuple[str, str]] = set()
        scanned_rows = 0

        def _scan_table(db_rel: str, table_name: str, tid: str) -> tuple[str, int] | None:
            nonlocal scanned_rows
            if scanned_rows >= max_total_rows:
                return None
            try:
                cols = self._w._table_columns(db_rel, table_name)
                type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
                if not type_col:
                    return None
                limit_n = min(max_rows_per_table, max_total_rows - scanned_rows)
                rows = self._w.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE (("{type_col}" & 4294967295) = 47 OR "{type_col}" = 34359738417) ORDER BY local_id DESC LIMIT ?',
                    (limit_n,),
                )
            except Exception:
                return None

            scanned_rows += len(rows)
            fallback_hit: tuple[str, int] | None = None
            for crow in rows:
                raw_mc = crow.get("message_content", crow.get("content", crow.get("strContent", "")))
                dec_mc = decompress_wcdb_field(raw_mc)
                mc_str = (
                    dec_mc.decode("utf-8", errors="replace")
                    if isinstance(dec_mc, (bytes, bytearray))
                    else str(dec_mc or "")
                )
                if clean_md5 not in mc_str.lower():
                    continue
                parsed_c = parse_wcdb_message(
                    dict(crow),
                    tid,
                    self_wxid=self._w.self_wxid,
                    sender_name_resolver=self._w._resolve_sender_name,
                )
                cdata = parsed_c.get("data") or {}
                if str(cdata.get("msg_type") or "") != "sticker":
                    continue
                cmedia = cdata.get("media") if isinstance(cdata.get("media"), dict) else {}
                chints = parsed_c.get("media_hints") or {}
                if clean_md5 != str(cmedia.get("md5") or "").strip().lower() and clean_md5 not in (
                    chints.get("md5s") or ()
                ):
                    continue
                hit_pair = (tid, int(crow["local_id"]))
                if any(cmedia.get(k) for k in ("cdn_url", "extern_url", "encrypt_url", "thumb_url")):
                    return hit_pair
                if fallback_hit is None:
                    fallback_hit = hit_pair
            return fallback_hit

        for ctid in candidate_threads:
            ct = (ctid or "").strip()
            if not ct:
                continue
            found = self.find_thread_table(ct)
            if found is None:
                continue
            db_rel, table_name = found
            key = (db_rel, table_name.lower())
            if key in checked_tables:
                continue
            checked_tables.add(key)
            hit = _scan_table(db_rel, table_name, ct)
            if hit is not None:
                return hit

        for db_rel in self._w._list_message_dbs():
            if scanned_rows >= max_total_rows:
                break
            try:
                t_rows = self._w.pool.query(
                    db_rel,
                    "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) LIKE 'msg_%'",
                )
            except Exception:
                continue
            name_map = self._w._get_name2id_map(db_rel)
            reloaded = False
            for tr in t_rows:
                if scanned_rows >= max_total_rows:
                    break
                tname = str(tr.get("name") or "")
                tlow = tname.lower()
                if not tname or (db_rel, tlow) in checked_tables:
                    continue
                checked_tables.add((db_rel, tlow))
                uname = name_map.get(tlow, "")
                if not uname and not reloaded:
                    name_map = self._w._load_name2id_map(db_rel)
                    reloaded = True
                    uname = name_map.get(tlow, "")
                if not uname:
                    continue
                hit = _scan_table(db_rel, tname, uname)
                if hit is not None:
                    return hit
        return None

    def enrich_chat_history_stickers_from_wcdb(self, data: dict[str, Any]) -> None:
        """Enrich `49/19` sticker items (and `[动画表情]` text placeholders) from original WCDB `local_type=47` rows."""
        chat_history = data.get("chat_history")
        if not isinstance(chat_history, dict):
            return
        thread_id = str(data.get("thread_id") or "").strip()
        anchor_ts = int(data.get("create_time") or 0)
        contact_index = self._build_contact_name_index()

        def _has_sticker_cdn(entry: dict[str, Any]) -> bool:
            return any(
                str(entry.get(k) or "").strip().startswith(("http://", "https://"))
                for k in ("cdn_url", "extern_url", "encrypt_url", "thumb_url", "sticker_url")
            )

        def _is_sticker_placeholder(entry: dict[str, Any]) -> bool:
            if str(entry.get("type") or "") != "text":
                return False
            content = str(entry.get("content") or "").strip()
            return bool(content) and content.lower() in _STICKER_TEXT_PLACEHOLDERS

        def _apply_source_sticker(entry: dict[str, Any], src_tid: str, src_lid: int) -> bool:
            src_uid = f"{src_tid}:{src_lid}"
            src_item = self._w.get_message_item(src_tid, msg_uid=src_uid)
            if not isinstance(src_item, dict) or str(src_item.get("msg_type") or "") != "sticker":
                return False
            media = src_item.get("media") if isinstance(src_item.get("media"), dict) else {}
            if entry.get("type") != "sticker":
                entry["type"] = "sticker"
            src_md5 = str(media.get("md5") or "").strip().lower()
            if src_md5 and not entry.get("md5"):
                entry["md5"] = src_md5
            for url_key in ("cdn_url", "extern_url", "encrypt_url", "thumb_url"):
                u_val = str(media.get(url_key) or "").strip()
                if u_val.startswith(("http://", "https://")) and not entry.get(url_key):
                    entry[url_key] = u_val
            src_aes = str(media.get("aes_key") or "").strip()
            if src_aes and not entry.get("aes_key"):
                entry["aes_key"] = src_aes
            src_svr = str(src_item.get("svr_id") or "").strip()
            if src_svr and not entry.get("from_svr_id"):
                entry["from_svr_id"] = src_svr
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
            if entry.get("md5") and (not _has_sticker_cdn(entry) or not entry.get("aes_key")):
                self._w._contacts.enrich_chat_history_stickers({"items": [entry]})
            return True

        def _walk(nodes: Any, cur_ch: dict[str, Any]) -> None:
            if not isinstance(nodes, list):
                return
            for entry in nodes:
                if not isinstance(entry, dict):
                    continue
                is_stk = str(entry.get("type") or "") == "sticker"
                is_ph = _is_sticker_placeholder(entry)
                need_enrich = is_ph or (
                    is_stk and (not _has_sticker_cdn(entry) or not entry.get("aes_key") or not entry.get("md5"))
                )
                if need_enrich:
                    cand_threads, expected_sender = self.collect_history_candidate_threads(
                        thread_id,
                        cur_ch,
                        entry,
                        contact_index=contact_index,
                    )
                    src_hit = self.find_history_source_message(
                        candidate_threads=cand_threads,
                        item_type="sticker",
                        from_svr_id=str(entry.get("from_svr_id") or ""),
                        timestamp=int(entry.get("timestamp") or 0),
                        raw_time=str(entry.get("time") or ""),
                        anchor_ts=anchor_ts,
                        md5=str(entry.get("md5") or ""),
                        size=int(entry.get("size") or 0),
                        expected_sender_id=expected_sender,
                        require_sender_match=is_ph,
                    )
                    if src_hit is not None:
                        _apply_source_sticker(entry, src_hit[0], src_hit[1])

                nested = entry.get("nested_items")
                if isinstance(nested, list) and nested:
                    nested_ch = {"title": entry.get("nested_title") or "", "items": nested}
                    _walk(nested, nested_ch)

        _walk(chat_history.get("items"), chat_history)

    def enrich_chat_history_links_from_wcdb(self, data: dict[str, Any]) -> None:
        """Enrich `49/19` link / Official Account items from original WCDB `49/5` rows when XML omits source/thumb."""
        chat_history = data.get("chat_history")
        if not isinstance(chat_history, dict):
            return
        thread_id = str(data.get("thread_id") or "").strip()
        anchor_ts = int(data.get("create_time") or 0)
        contact_index = self._build_contact_name_index()

        def _has_thumb(entry: dict[str, Any]) -> bool:
            return any(
                str(entry.get(k) or "").strip().startswith(("http://", "https://"))
                for k in ("thumb_url", "cdn_thumb_url")
            )

        def _has_specific_source(entry: dict[str, Any]) -> bool:
            src = str(entry.get("source_name") or "").strip()
            return bool(src) and src != "微信公众号"

        def _apply_source_link(entry: dict[str, Any], src_tid: str, src_lid: int) -> bool:
            src_uid = f"{src_tid}:{src_lid}"
            src_item = self._w.get_message_item(src_tid, msg_uid=src_uid)
            if not isinstance(src_item, dict) or str(src_item.get("msg_type") or "") != "link":
                return False
            slink = src_item.get("link") if isinstance(src_item.get("link"), dict) else {}
            if not slink:
                return False
            src_url = str(slink.get("url") or "").strip()
            entry_url = str(entry.get("url") or "").strip()
            if entry_url and src_url and src_url != entry_url:
                return False
            if src_url and not entry_url:
                entry["url"] = src_url
            src_name = str(slink.get("source_name") or "").strip()
            if src_name and (not _has_specific_source(entry)):
                entry["source_name"] = src_name
            src_wxid = str(slink.get("source_wxid") or "").strip()
            if src_wxid and not entry.get("source_wxid"):
                entry["source_wxid"] = src_wxid
            src_app = str(slink.get("app_name") or "").strip()
            if src_app and not entry.get("app_name"):
                entry["app_name"] = src_app
            if not _has_thumb(entry):
                for tk in ("thumb_1_1_url", "thumb_url", "cover_235_url"):
                    tu = str(slink.get(tk) or "").strip()
                    if tu.startswith(("http://", "https://")):
                        entry["thumb_url"] = tu
                        break
            src_desc = str(slink.get("description") or "").strip()
            if src_desc and (not entry.get("content") or entry.get("content") == "[链接]"):
                entry["content"] = src_desc
            return True

        def _walk(nodes: Any, cur_ch: dict[str, Any]) -> None:
            if not isinstance(nodes, list):
                return
            for entry in nodes:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("type") or "") == "link" and (
                    not _has_thumb(entry) or not _has_specific_source(entry)
                ):
                    cand_threads, expected_sender = self.collect_history_candidate_threads(
                        thread_id,
                        cur_ch,
                        entry,
                        contact_index=contact_index,
                    )
                    src_hit = self.find_history_source_message(
                        candidate_threads=cand_threads,
                        item_type="link",
                        from_svr_id=str(entry.get("from_svr_id") or ""),
                        timestamp=int(entry.get("timestamp") or 0),
                        raw_time=str(entry.get("time") or ""),
                        anchor_ts=anchor_ts,
                        expected_sender_id=expected_sender,
                        expected_url=str(entry.get("url") or ""),
                        expected_title=str(entry.get("title") or ""),
                    )
                    if src_hit is not None:
                        _apply_source_link(entry, src_hit[0], src_hit[1])
                if (
                    str(entry.get("type") or "") == "link"
                    and not _has_thumb(entry)
                    and thread_id
                    and self._w.has_local_history_link_thumb(thread_id, entry)
                ):
                    entry["has_local_thumb"] = True

                nested = entry.get("nested_items")
                if isinstance(nested, list) and nested:
                    nested_ch = {"title": entry.get("nested_title") or "", "items": nested}
                    _walk(nested, nested_ch)

        _walk(chat_history.get("items"), chat_history)

    def find_history_source_message(
        self,
        *,
        candidate_threads: Sequence[str],
        item_type: str,
        from_svr_id: str = "",
        timestamp: int = 0,
        raw_time: str = "",
        anchor_ts: int = 0,
        md5: str = "",
        size: int = 0,
        expected_sender_id: str = "",
        require_sender_match: bool = False,
        expected_url: str = "",
        expected_title: str = "",
    ) -> tuple[str, int] | None:
        """Locate original `(thread_id, local_id)` in WCDB for a `49/19` sub-item by `svr_id`, `(chat, time, type)`, or sticker MD5."""
        clean_svr = (from_svr_id or "").strip()
        clean_md5 = (md5 or "").strip().lower()
        dedup_threads: list[str] = []
        for t in candidate_threads:
            ct = (t or "").strip()
            if ct and ct not in dedup_threads:
                dedup_threads.append(ct)

        # 1. Exact `server_id` / `svr_id` lookup across candidate threads, then remaining message tables
        if clean_svr and clean_svr != "0":
            checked_tables: set[tuple[str, str]] = set()
            for ctid in dedup_threads:
                found = self.find_thread_table(ctid)
                if found is None:
                    continue
                db_rel, table_name = found
                checked_tables.add((db_rel, table_name.lower()))
                try:
                    cols = self._w._table_columns(db_rel, table_name)
                    hit = self._query_row_by_uid_or_svr(
                        db_rel, table_name, cols, target_local_id=0, clean_svr=clean_svr
                    )
                except Exception:
                    hit = None
                if hit is not None and hit.get("local_id") is not None:
                    return ctid, int(hit["local_id"])

            for db_rel in self._w._list_message_dbs():
                try:
                    t_rows = self._w.pool.query(
                        db_rel,
                        "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) LIKE 'msg_%'",
                    )
                except Exception:
                    continue
                name_map = self._w._get_name2id_map(db_rel)
                reloaded = False
                for tr in t_rows:
                    tname = str(tr.get("name") or "")
                    tlow = tname.lower()
                    if not tname or (db_rel, tlow) in checked_tables:
                        continue
                    checked_tables.add((db_rel, tlow))
                    try:
                        cols = self._w._table_columns(db_rel, tname)
                        hit = self._query_row_by_uid_or_svr(
                            db_rel, tname, cols, target_local_id=0, clean_svr=clean_svr
                        )
                    except Exception:
                        hit = None
                    if hit is not None and hit.get("local_id") is not None:
                        uname = name_map.get(tlow, "")
                        if not uname and not reloaded:
                            name_map = self._w._load_name2id_map(db_rel)
                            reloaded = True
                            uname = name_map.get(tlow, "")
                        if uname:
                            return uname, int(hit["local_id"])

        # 2. Candidate thread + timestamp/minute window + message type match (when `fromnewmsgid` is omitted)
        win = _parse_history_source_time_window(timestamp, raw_time, anchor_ts=anchor_ts)
        if win is not None and dedup_threads:
            ts_lo, ts_hi, target_ts = win
            clean_sender = (expected_sender_id or "").strip()

            def _matches_type(raw_t: int) -> bool:
                base_t = raw_t & 0xFFFFFFFF
                sub_t = (raw_t >> 32) & 0xFFFFFFFF
                if item_type == "image":
                    return base_t == 3
                if item_type == "video":
                    return base_t in (43, 62)
                if item_type == "sticker":
                    return base_t == 47 or (base_t == 49 and sub_t in (0, 8))
                if item_type == "file":
                    return base_t == 49 and sub_t in (0, 6, 130)
                if item_type == "link":
                    return base_t == 49 and sub_t in (0, 5, 33, 36, 3, 76, 4)
                return False

            clean_exp_url = (expected_url or "").strip()
            clean_exp_title = (expected_title or "").strip()
            best_match: tuple[str, int] | None = None
            best_score: tuple[int, int, int, int] | None = None

            for ctid in dedup_threads:
                found = self.find_thread_table(ctid)
                if found is None:
                    continue
                db_rel, table_name = found
                try:
                    cols = self._w._table_columns(db_rel, table_name)
                    ctime_col = next((c for c in ("create_time", "CreateTime") if c in cols), "")
                    type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
                    if not ctime_col or not type_col:
                        continue
                    rows = self._w.pool.query(
                        db_rel,
                        f'SELECT * FROM "{table_name}" WHERE "{ctime_col}" BETWEEN ? AND ? ORDER BY local_id ASC LIMIT 30',
                        (ts_lo, ts_hi),
                    )
                except Exception:
                    continue

                name_map = self._w._get_name2id_map(db_rel)
                name_map_reloaded = False
                for crow in rows:
                    raw_t = int(crow.get(type_col, 0) or 0)
                    if not _matches_type(raw_t):
                        continue
                    enriched_c = dict(crow)
                    if not enriched_c.get("sender_id") and enriched_c.get("real_sender_id") is not None:
                        rsid_key = f"id:{enriched_c['real_sender_id']}"
                        mapped_sid = name_map.get(rsid_key, "")
                        if not mapped_sid and not name_map_reloaded:
                            name_map = self._w._load_name2id_map(db_rel)
                            name_map_reloaded = True
                            mapped_sid = name_map.get(rsid_key, "")
                        if mapped_sid:
                            enriched_c["sender_id"] = mapped_sid
                    parsed_c = parse_wcdb_message(
                        enriched_c,
                        ctid,
                        self_wxid=self._w.self_wxid,
                        sender_name_resolver=self._w._resolve_sender_name,
                    )
                    cdata = parsed_c.get("data") or {}
                    if str(cdata.get("msg_type") or "") != item_type:
                        continue
                    chints = parsed_c.get("media_hints") or {}
                    cmedia = cdata.get("media") if isinstance(cdata.get("media"), dict) else {}
                    clink = cdata.get("link") if isinstance(cdata.get("link"), dict) else {}

                    if item_type == "link":
                        row_url = str(clink.get("url") or "").strip()
                        row_title = str(clink.get("title") or "").strip()
                        if clean_exp_url and row_url and row_url != clean_exp_url:
                            continue
                        md5_hit = 1 if (clean_exp_url and row_url == clean_exp_url) else 0
                        size_hit = 1 if (clean_exp_title and row_title == clean_exp_title) else 0
                    else:
                        md5_hit = 1 if (
                            clean_md5
                            and (
                                clean_md5 == str(cmedia.get("md5") or "").strip().lower()
                                or clean_md5 in (chints.get("md5s") or ())
                            )
                        ) else 0
                        csize = int(cmedia.get("declared_size") or cmedia.get("size") or 0)
                        size_hit = 1 if (
                            size > 0 and csize > 0 and abs(csize - size) <= max(64, int(size * 0.08))
                        ) else 0
                    sender_hit = 0
                    if clean_sender:
                        row_sid = str(cdata.get("sender_id") or "").strip()
                        if self._w.self_wxid and clean_sender == self._w.self_wxid:
                            sender_hit = 1 if bool(cdata.get("is_sender")) else 0
                        elif row_sid:
                            sender_hit = 1 if row_sid == clean_sender else 0
                        elif not bool(cdata.get("is_sender")):
                            sender_hit = 1
                        if require_sender_match and sender_hit == 0:
                            continue
                    row_ts = int(crow.get(ctime_col, 0) or 0)
                    score = (md5_hit, size_hit, sender_hit, -abs(row_ts - target_ts))
                    if best_score is None or score > best_score:
                        best_score = score
                        best_match = (ctid, int(crow["local_id"]))

            if best_match is not None:
                return best_match

        # 3. Sticker MD5 fallback across candidate threads & remaining WCDB `local_type=47` rows
        if item_type == "sticker" and clean_md5:
            return self.find_sticker_by_md5(clean_md5, candidate_threads=dedup_threads)

        return None

    def inspect_target_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        max_offset: int = _VIEWPORT_OFFSET_LIMIT,
    ) -> dict[str, Any] | None:
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid or (not clean_uid and not clean_svr):
            return None

        found = self.find_thread_table(clean_tid)
        if found is None:
            return None
        db_rel, table_name = found

        target_local_id = 0
        if clean_uid:
            tail = clean_uid.rsplit(":", 1)[-1].strip()
            if tail.isdigit():
                target_local_id = int(tail)

        try:
            cols = self._w._table_columns(db_rel, table_name)
            target_row = self._query_row_by_uid_or_svr(
                db_rel,
                table_name,
                cols,
                target_local_id=target_local_id,
                clean_svr=clean_svr,
            )
        except Exception:
            return None

        if target_row is None:
            return None

        name_map = self._w._get_name2id_map(db_rel)
        enriched = dict(target_row)
        if not enriched.get("sender_id") and enriched.get("real_sender_id") is not None:
            rsid_key = f"id:{enriched['real_sender_id']}"
            mapped = name_map.get(rsid_key, "")
            if not mapped:
                name_map = self._w._load_name2id_map(db_rel)
                mapped = name_map.get(rsid_key, "")
            if mapped:
                enriched["sender_id"] = mapped

        parsed = parse_wcdb_message(
            enriched,
            clean_tid,
            self_wxid=self._w.self_wxid,
            sender_name_resolver=self._w._resolve_sender_name,
        )
        data = parsed.get("data") or {}
        local_id = int(target_row["local_id"])
        resolved_svr = str(data.get("svr_id") or clean_svr or "")
        msg_type = str(data.get("msg_type") or "unknown")
        is_outbound = self.is_row_outbound(target_row, cols, name_map) or bool(data.get("is_sender"))

        side_offset, total_offset = self._compute_viewport_offsets(
            db_rel,
            table_name,
            cols,
            name_map,
            local_id,
            match_outbound=is_outbound,
            max_offset=max_offset,
        )

        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        ch = data.get("channels") if isinstance(data.get("channels"), dict) else {}
        sender_id_str = str(data.get("sender_id") or "")
        sender_name_str = str(data.get("sender_name") or "")
        sender_aliases: list[str] = []
        for cand_name in (sender_name_str, self._w.self_nickname if is_outbound else ""):
            cn = str(cand_name or "").strip()
            if cn and cn not in sender_aliases:
                sender_aliases.append(cn)
        contacts_repo = getattr(self._w, "_contacts", None)
        contacts_cache = getattr(contacts_repo, "contacts_cache", None) if contacts_repo is not None else None
        if sender_id_str and isinstance(contacts_cache, dict):
            c_info = contacts_cache.get(sender_id_str)
            if isinstance(c_info, dict):
                for ck in ("remark", "nickname", "alias"):
                    cv = str(c_info.get(ck) or "").strip()
                    if cv and cv not in sender_aliases:
                        sender_aliases.append(cv)
        out_meta: dict[str, Any] = {
            "local_id": local_id,
            "svr_id": resolved_svr,
            "msg_uid": f"{clean_tid}:{local_id}",
            "msg_type": msg_type,
            "is_outbound": is_outbound,
            "sender_id": sender_id_str,
            "sender_name": sender_name_str,
            "sender_aliases": sender_aliases,
            "text": str(data.get("text") or ""),
            "filename": str(media.get("filename") or ""),
            "side_offset": side_offset,
            "total_offset": total_offset,
        }
        if ch:
            out_meta["channels_title"] = str(ch.get("title") or "")
            out_meta["channels_author"] = str(ch.get("author") or ch.get("host") or "")
        return out_meta

    def list_recent_messages_window(
        self,
        thread_id: str,
        *,
        min_local_id: int,
        context_before: int = 4,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        """Return chronological visible message metadata from `min_local_id` (plus context above) to latest.

        Used by native WeChat multi-select forwarding to align the visible AT-SPI viewport slice
        contiguously against the full WCDB chat tail (eliminating duplicate-sticker and substring collisions).
        """
        clean_tid = (thread_id or "").strip()
        if not clean_tid:
            return []
        found = self.find_thread_table(clean_tid)
        if found is None:
            return []
        db_rel, table_name = found
        try:
            cols = self._w._table_columns(db_rel, table_name)
            type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
            non_sys_sql = f' AND ("{type_col}" & 4294967295) NOT IN (10000, 10002)' if type_col else ""
            before_rows: list[dict[str, Any]] = []
            if context_before > 0 and min_local_id > 0:
                raw_before = self._w.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE local_id < ?{non_sys_sql} ORDER BY local_id DESC LIMIT ?',
                    (int(min_local_id), max(1, int(context_before) * 3)),
                )
                for row in raw_before:
                    raw_t = int(row.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0
                    if raw_t in (10000, 10002):
                        continue
                    before_rows.append(row)
                    if len(before_rows) >= context_before:
                        break
                before_rows.reverse()

            after_cap = max(200, int(limit) * 2)
            after_rows = list(
                self._w.pool.query(
                    db_rel,
                    f'SELECT * FROM "{table_name}" WHERE local_id >= ?{non_sys_sql} ORDER BY local_id DESC LIMIT ?',
                    (int(min_local_id), after_cap),
                )
            )
            after_rows.reverse()
            if len(after_rows) >= after_cap and int(after_rows[0].get("local_id") or 0) > int(min_local_id):
                # More than `after_cap` non-system rows exist between `min_local_id` and latest; refuse gapped window.
                return []
        except Exception:
            return []

        name_map = self._w._get_name2id_map(db_rel)
        contacts_repo = getattr(self._w, "_contacts", None)
        contacts_cache = getattr(contacts_repo, "contacts_cache", None) if contacts_repo is not None else None
        out: list[dict[str, Any]] = []
        seen_lids: set[int] = set()
        for row in (*before_rows, *after_rows):
            lid = int(row.get("local_id") or 0)
            if lid <= 0 or lid in seen_lids:
                continue
            raw_t = int(row.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0
            if raw_t in (10000, 10002):
                continue
            seen_lids.add(lid)
            enriched = dict(row)
            if not enriched.get("sender_id") and enriched.get("real_sender_id") is not None:
                mapped = name_map.get(f"id:{enriched['real_sender_id']}", "")
                if mapped:
                    enriched["sender_id"] = mapped
            parsed = parse_wcdb_message(
                enriched,
                clean_tid,
                self_wxid=self._w.self_wxid,
                sender_name_resolver=self._w._resolve_sender_name,
            )
            data = parsed.get("data") or {}
            msg_type = str(data.get("msg_type") or "unknown")
            if msg_type == "system":
                continue
            is_outbound = self.is_row_outbound(row, cols, name_map) or bool(data.get("is_sender"))
            media = data.get("media") if isinstance(data.get("media"), dict) else {}
            ch = data.get("channels") if isinstance(data.get("channels"), dict) else {}
            sender_id_str = str(data.get("sender_id") or "")
            sender_name_str = str(data.get("sender_name") or "")
            sender_aliases: list[str] = []
            for cand_name in (sender_name_str, self._w.self_nickname if is_outbound else ""):
                cn = str(cand_name or "").strip()
                if cn and cn not in sender_aliases:
                    sender_aliases.append(cn)
            if sender_id_str and isinstance(contacts_cache, dict):
                c_info = contacts_cache.get(sender_id_str)
                if isinstance(c_info, dict):
                    for ck in ("remark", "nickname", "alias"):
                        cv = str(c_info.get(ck) or "").strip()
                        if cv and cv not in sender_aliases:
                            sender_aliases.append(cv)
            item_meta: dict[str, Any] = {
                "local_id": lid,
                "svr_id": str(data.get("svr_id") or ""),
                "msg_uid": f"{clean_tid}:{lid}",
                "msg_type": msg_type,
                "is_outbound": is_outbound,
                "sender_id": sender_id_str,
                "sender_name": sender_name_str,
                "sender_aliases": sender_aliases,
                "text": str(data.get("text") or ""),
                "filename": str(media.get("filename") or ""),
            }
            if ch:
                item_meta["channels_title"] = str(ch.get("title") or "")
            out.append(item_meta)
        return out

    def inspect_latest_incoming_message(self, thread_id: str) -> dict[str, Any] | None:
        clean_tid = (thread_id or "").strip()
        if not clean_tid:
            return None
        found = self.find_thread_table(clean_tid)
        if found is None:
            return None
        db_rel, table_name = found
        try:
            cols = self._w._table_columns(db_rel, table_name)
            type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
            select_cols = ["local_id"]
            if type_col:
                select_cols.append(f'"{type_col}"')
            for c in ("is_sender", "IsSender", "real_sender_id"):
                if c in cols:
                    select_cols.append(f'"{c}"')
            rows = self._w.pool.query(
                db_rel,
                f'SELECT {", ".join(select_cols)} FROM "{table_name}" ORDER BY local_id DESC LIMIT 30',
            )
        except Exception:
            return None

        name_map = self._w._get_name2id_map(db_rel)
        for row in rows:
            raw_t = int(row.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0
            if raw_t in (10000, 10002):
                continue
            if not self.is_row_outbound(row, cols, name_map):
                lid = int(row["local_id"])
                return self.inspect_target_message(clean_tid, msg_uid=f"{clean_tid}:{lid}")
        return None

    def query_pat_after(self, thread_id: str, after_local_id: int) -> dict[str, Any] | None:
        found = self.find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found
        try:
            rows = self._w.pool.query(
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
                self_wxid=self._w.self_wxid,
                sender_name_resolver=self._w._resolve_sender_name,
            )
            data = parsed.get("data") or {}
            txt = str(data.get("text") or "")
            if data.get("msg_type") == "pat" or any(
                k in txt.lower() for k in ("拍了拍", "tickled", "patted", "nudged")
            ):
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

    # ------------------------------------------------------------------
    # Unified async `wait_for_*` methods
    # ------------------------------------------------------------------

    async def wait_for_outbound_messages(
        self,
        thread_id: str,
        after_local_id: int,
        expected_count: int = 1,
        timeout: float = 12.0,
    ) -> list[dict[str, Any]]:
        need = max(1, int(expected_count))
        res = await self.poll_until(
            lambda: self.query_outbound_list_after(thread_id, after_local_id, limit=need),
            timeout=timeout,
            is_complete=lambda hits: len(hits) >= need,
            on_timeout_return=lambda hits: hits or [],
        )
        return (res or [])[:need]

    async def wait_for_payment_claim(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        kind: str,
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        return await self.poll_until(
            lambda: self.query_payment_claim_after(thread_id, after_local_id, kind=kind),
            timeout=timeout,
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
        return await self.poll_until(
            lambda: self.query_revoke_confirm(thread_id, target_local_id, after_local_id, svr_id=svr_id),
            timeout=timeout,
        )

    async def wait_for_outbound_moment(
        self,
        after_tid_u64: int,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any] | None:
        return await self.poll_until(
            lambda: self._w.sns.find_new_self_moment_after(after_tid_u64, self._w.self_wxid),
            timeout=timeout,
        )

    async def wait_for_moment_like_state(
        self,
        moment_id: str,
        *,
        expected_liked: bool,
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        def _probe() -> dict[str, Any] | None:
            post = self._w.sns.get_moment(moment_id)
            if isinstance(post, dict) and bool(post.get("likedByMe")) == expected_liked:
                return post
            return None

        return await self.poll_until(_probe, timeout=timeout)

    async def wait_for_moment_comment(
        self,
        moment_id: str,
        *,
        expected_text: str,
        before_self_count: int = 0,
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        want = " ".join((expected_text or "").split()).strip()
        me = (self._w.self_wxid or "").strip()

        def _probe() -> dict[str, Any] | None:
            post = self._w.sns.get_moment(moment_id)
            if not isinstance(post, dict):
                return None
            comments = [c for c in (post.get("comments") or []) if isinstance(c, dict)]
            matching = [
                c
                for c in comments
                if (not me or str(c.get("user") or "").strip() == me)
                and " ".join(str(c.get("text") or "").split()).strip() == want
            ]
            if len(matching) > before_self_count:
                return post
            return None

        return await self.poll_until(_probe, timeout=timeout)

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
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid and clean_uid and ":" in clean_uid:
            clean_tid = clean_uid.rpartition(":")[0]
        if not clean_tid:
            return None

        def _probe_once(*, force_refresh: bool = False) -> dict[str, Any] | None:
            item = self._w.get_message_item(
                clean_tid,
                msg_uid=clean_uid,
                svr_id=clean_svr,
                force_refresh=force_refresh,
            )
            if not isinstance(item, dict):
                return None
            resolved_uid = str(item.get("msg_uid") or clean_uid)
            if not resolved_uid:
                return None
            return self._w.resolve_media(resolved_uid, tier="full")

        def _satisfies_goal(hit: dict[str, Any] | None) -> bool:
            if hit is None:
                return False
            cur_size = int(hit.get("size") or 0)
            if cur_size <= 0:
                return False
            is_orig = bool(hit.get("is_original", True))
            if require_original and not is_orig:
                return False
            if min_better_than_size > 0 and not is_orig and cur_size <= min_better_than_size:
                return False
            return True

        def _is_incomplete_stream(hit: dict[str, Any] | None) -> bool:
            if hit is None:
                return False
            return is_likely_incomplete_stream_write(
                int(hit.get("size") or 0),
                int(hit.get("declared_size") or 0),
                msg_type=str(hit.get("msg_type") or ""),
            )

        # Fast-path: check current disk state (forcing mtime refresh when caller actively waits)
        immediate = _probe_once(force_refresh=(timeout > 0 or require_original or min_better_than_size > 0))
        if timeout <= 0:
            return immediate
        if _satisfies_goal(immediate) and not _is_incomplete_stream(immediate):
            return immediate

        last_seen_size = -1
        last_size_changed_at = time.monotonic()
        stall_grace_s = min(1.5, max(0.65, float(timeout) * 0.15))

        def _stable_probe() -> dict[str, Any] | None:
            nonlocal last_seen_size, last_size_changed_at
            hit = _probe_once(force_refresh=True)
            if not _satisfies_goal(hit):
                return None
            assert hit is not None
            cur_size = int(hit.get("size") or 0)
            now_m = time.monotonic()
            if cur_size != last_seen_size:
                last_seen_size = cur_size
                last_size_changed_at = now_m
                if timeout <= 0.2 and not _is_incomplete_stream(hit):
                    return hit
                return None
            if _is_incomplete_stream(hit) and timeout > 0.2 and (now_m - last_size_changed_at) < stall_grace_s:
                return None
            return hit

        res = await self.poll_until(
            _stable_probe,
            timeout=timeout,
            poll_interval=0.20,
            use_media_backoff=True,
            on_timeout_return=lambda _: _probe_once(force_refresh=True),
        )
        return res

    async def wait_for_pat_confirm(
        self,
        thread_id: str,
        after_local_id: int,
        *,
        timeout: float = 4.0,
    ) -> dict[str, Any] | None:
        return await self.poll_until(
            lambda: self.query_pat_after(thread_id, after_local_id),
            timeout=timeout,
        )

    async def wait_for_new_contact(
        self,
        wxid: str = "",
        *,
        nickname: str = "",
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        return await self.poll_until(
            lambda: self._w.find_friend_contact(wxid, nickname=nickname),
            timeout=timeout,
        )
