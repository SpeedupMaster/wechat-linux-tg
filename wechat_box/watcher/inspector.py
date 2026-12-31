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
from wechat_box.parser import extract_voice_transcript, parse_wcdb_message
from wechat_box.watcher.media_locator import evaluate_landed_media_quality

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


def _parse_history_source_time_window(
    timestamp: int,
    raw_time: str,
    *,
    anchor_ts: int = 0,
) -> tuple[int, int, int] | None:
    """Return `(ts_lo, ts_hi, target_ts)` in Unix seconds for `<srcMsgCreateTime>` or `<sourcetime>`."""
    if 946_684_800 <= int(timestamp or 0) < 4_102_444_800:
        ts = int(timestamp)
        return ts - 3, ts + 3, ts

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
        return (base - 3, base + 3, base) if has_sec else (base - 2, base + 61, base + 30)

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
        return (base - 3, base + 3, base) if has_sec else (base - 2, base + 61, base + 30)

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
                # Bind typed integer / string directly without wrapping column in `CAST(...)`
                # so SQLite can utilize indexes on `server_id` / `svr_id` / `MsgSvrID`.
                if _is_int_string(clean_svr):
                    rows = self._w.pool.query(
                        db_rel,
                        f'SELECT * FROM "{table_name}" WHERE "{svr_col}" IN (?, ?) ORDER BY local_id DESC LIMIT 1',
                        (int(clean_svr, 10), clean_svr),
                    )
                else:
                    rows = self._w.pool.query(
                        db_rel,
                        f'SELECT * FROM "{table_name}" WHERE "{svr_col}" = ? ORDER BY local_id DESC LIMIT 1',
                        (clean_svr,),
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
        try:
            later_rows = self._w.pool.query(
                db_rel,
                f'SELECT {col_sql} FROM "{table_name}" WHERE local_id > ? ORDER BY local_id ASC LIMIT ?',
                (int(local_id), _VIEWPORT_OFFSET_LIMIT),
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
            if norm_kind == "transfer":
                if payment.get("paysubtype") == 3 or any(k in text for k in ("已收款", "已接收", "你已收款")):
                    matched = True
            elif norm_kind == "red_packet":
                if msg_type == "system" and any(k in text for k in ("领取了", "红包")):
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
        )

        return {
            "eligible": True,
            "reason": "",
            "local_id": local_id,
            "svr_id": resolved_svr,
            "msg_type": msg_type,
            "text": str(data.get("text") or ""),
            "outbound_offset": outbound_offset,
            "total_offset": total_offset,
        }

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

    def inspect_voice_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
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

        type_col = next((c for c in ("local_type", "type", "Type") if c in cols), "")
        raw_type = int(target_row.get(type_col, 0) or 0) & 0xFFFFFFFF if type_col else 0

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

        if raw_type != 34 or msg_type != "voice" or event_type != "message.created":
            return {
                "is_voice": False,
                "local_id": local_id,
                "svr_id": resolved_svr,
                "msg_type": msg_type,
            }

        is_outbound = self.is_row_outbound(target_row, cols, name_map) or bool(data.get("is_sender"))
        side_offset, total_offset = self._compute_viewport_offsets(
            db_rel,
            table_name,
            cols,
            name_map,
            local_id,
            match_outbound=is_outbound,
        )

        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        dur_raw = float(media.get("duration_sec") or 0.0)
        duration_sec = max(1, int(round(dur_raw))) if dur_raw > 0 else 0

        packed_raw = target_row.get("packed_info_data", target_row.get("bytes_extra", target_row.get("BytesExtra")))
        tr = extract_voice_transcript(packed_raw)
        final_tr = tr if (tr and tr.get("status") in ("done", "failed")) else None

        return {
            "is_voice": True,
            "local_id": local_id,
            "svr_id": resolved_svr,
            "msg_type": "voice",
            "is_outbound": is_outbound,
            "side_offset": side_offset,
            "total_offset": total_offset,
            "duration_sec": duration_sec,
            "transcript": final_tr,
        }

    def query_voice_transcript(self, thread_id: str, local_id: int) -> dict[str, str] | None:
        found = self.find_thread_table(thread_id)
        if found is None:
            return None
        db_rel, table_name = found
        try:
            rows = self._w.pool.query(
                db_rel,
                f'SELECT * FROM "{table_name}" WHERE local_id = ? LIMIT 1',
                (int(local_id),),
            )
        except Exception:
            return None
        if not rows:
            return None
        row = dict(rows[0])
        packed_raw = row.get("packed_info_data", row.get("bytes_extra", row.get("BytesExtra")))
        tr = extract_voice_transcript(packed_raw)
        if tr and tr.get("status") in ("done", "failed"):
            return tr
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
            quality, is_original, declared_size, local_size = evaluate_landed_media_quality(
                full_path,
                thumb_path,
                msg_type=msg_type,
                media_meta=media,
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
            if media_hints.get("paths"):
                data["_packed_paths"] = list(media_hints["paths"])

        return data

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
    ) -> tuple[str, int] | None:
        """Locate original `(thread_id, local_id)` in WCDB for a `49/19` sub-item by `svr_id` or `(chat, time, type)`."""
        clean_svr = (from_svr_id or "").strip()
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
        if win is None or not dedup_threads:
            return None
        ts_lo, ts_hi, target_ts = win
        clean_md5 = (md5 or "").strip().lower()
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
            return False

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

            for crow in rows:
                raw_t = int(crow.get(type_col, 0) or 0)
                if not _matches_type(raw_t):
                    continue
                parsed_c = parse_wcdb_message(
                    dict(crow),
                    ctid,
                    self_wxid=self._w.self_wxid,
                    sender_name_resolver=self._w._resolve_sender_name,
                )
                cdata = parsed_c.get("data") or {}
                if str(cdata.get("msg_type") or "") != item_type:
                    continue
                chints = parsed_c.get("media_hints") or {}
                cmedia = cdata.get("media") if isinstance(cdata.get("media"), dict) else {}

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
                    if self._w.self_wxid and clean_sender == self._w.self_wxid:
                        sender_hit = 1 if bool(cdata.get("is_sender")) else 0
                    elif str(cdata.get("sender_id") or "") == clean_sender or not bool(cdata.get("is_sender")):
                        sender_hit = 1
                row_ts = int(crow.get(ctime_col, 0) or 0)
                score = (md5_hit, size_hit, sender_hit, -abs(row_ts - target_ts))
                if best_score is None or score > best_score:
                    best_score = score
                    best_match = (ctid, int(crow["local_id"]))

        return best_match

    def inspect_target_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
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
        )

        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        ch = data.get("channels") if isinstance(data.get("channels"), dict) else {}
        out_meta: dict[str, Any] = {
            "local_id": local_id,
            "svr_id": resolved_svr,
            "msg_uid": f"{clean_tid}:{local_id}",
            "msg_type": msg_type,
            "is_outbound": is_outbound,
            "sender_id": str(data.get("sender_id") or ""),
            "sender_name": str(data.get("sender_name") or ""),
            "text": str(data.get("text") or ""),
            "filename": str(media.get("filename") or ""),
            "side_offset": side_offset,
            "total_offset": total_offset,
        }
        if ch:
            out_meta["channels_title"] = str(ch.get("title") or "")
            out_meta["channels_author"] = str(ch.get("author") or ch.get("host") or "")
        return out_meta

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
            if data.get("msg_type") == "pat" or ("拍了拍" in txt):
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

    async def wait_for_voice_transcript(
        self,
        thread_id: str,
        local_id: int,
        *,
        timeout: float = 25.0,
    ) -> dict[str, str] | None:
        return await self.poll_until(
            lambda: self.query_voice_transcript(thread_id, local_id),
            timeout=timeout,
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

        # Fast-path: check current disk state (forcing mtime refresh when caller actively waits)
        immediate = _probe_once(force_refresh=(timeout > 0 or require_original or min_better_than_size > 0))
        if timeout <= 0:
            return immediate
        if _satisfies_goal(immediate):
            return immediate

        last_seen_size = -1

        def _stable_probe() -> dict[str, Any] | None:
            nonlocal last_seen_size
            hit = _probe_once(force_refresh=True)
            if not _satisfies_goal(hit):
                return None
            assert hit is not None
            cur_size = int(hit.get("size") or 0)
            if last_seen_size == cur_size or timeout <= 0.2:
                return hit
            last_seen_size = cur_size
            return None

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
