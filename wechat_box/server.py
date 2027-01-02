"""aiohttp Unix Socket (and optional TCP) REST + SSE server for wechatd."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import inspect
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from aiohttp import web

from wechat_box.atspi_tree import (
    AtspiBackend,
    async_get_chat_workspace_root,
    detect_login_state,
    detect_logout_reason,
)
from wechat_box.sns import SnsError, SnsManager
from wechat_box.ui_queue import UIQueue, UIQueueError

logger = logging.getLogger(__name__)

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_EOF_SENTINEL = object()
_ORPHAN_STAGING_PATTERNS: tuple[str, ...] = ("wxup_*", "wxbatch_*", "wxvoice_*", "wxpyqup_*", "wxout_*")
_FORBIDDEN_FILE_PREFIXES: tuple[str, ...] = ("/proc/", "/sys/", "/etc/", "/dev/")
_FORBIDDEN_EXACT_PATHS: frozenset[str] = frozenset({"/proc", "/sys", "/etc", "/dev", "/run/wxbridge/token"})


def _error_response(code: str, message: str, status: int) -> web.Response:
    return web.json_response({"ok": False, "error": code, "message": message}, status=status)


def _parse_single_range(range_header: str, total_size: int) -> tuple[int, int] | None:
    """Parse an HTTP Range header (e.g. 'bytes=10-49', 'bytes=10-', 'bytes=-20').

    Returns inclusive (start, end) or raises ValueError on unsatisfiable/invalid range.
    """
    value = range_header.strip()
    if "," in value:
        value = value.split(",", 1)[0].strip()
    match = _RANGE_RE.match(value)
    if not match:
        raise ValueError(f"Malformed Range header: {range_header!r}")

    start_s, end_s = match.group(1), match.group(2)
    if not start_s and not end_s:
        raise ValueError("Empty byte range")
    if total_size <= 0:
        raise ValueError("Cannot satisfy range on empty resource")

    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            raise ValueError("Zero suffix range")
        start = max(0, total_size - suffix)
        end = total_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else total_size - 1
        if start >= total_size or end < start:
            raise ValueError(f"Range {start}-{end} out of bounds for size {total_size}")
        end = min(end, total_size - 1)

    return start, end


def _iter_file_range(path: Path, start: int, end: int, chunk_size: int = 65536) -> Iterator[bytes]:
    remaining = end - start + 1
    with path.open("rb") as fh:
        fh.seek(start)
        while remaining > 0:
            buf = fh.read(min(chunk_size, remaining))
            if not buf:
                break
            remaining -= len(buf)
            yield buf


async def _iter_sync_in_thread(sync_iter: Iterator[bytes]) -> AsyncIterator[bytes]:
    """Pull chunks from a blocking file/decryption iterator in a worker thread."""
    try:
        while True:
            chunk = await asyncio.to_thread(next, sync_iter, _EOF_SENTINEL)
            if chunk is _EOF_SENTINEL:
                break
            if isinstance(chunk, (bytes, bytearray)) and chunk:
                yield bytes(chunk)
    finally:
        close_fn = getattr(sync_iter, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(close_fn)


def _format_sse_event(event: dict[str, Any]) -> bytes:
    event_id = int(event["id"])
    event_type = str(event["type"])
    payload = {
        "id": event_id,
        "type": event_type,
        "timestamp": int(event.get("timestamp", int(time.time()))),
        "data": event.get("data", {}),
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event_id}\nevent: {event_type}\ndata: {encoded}\n\n".encode()


def _sanitize_filename(name: str) -> str:
    raw = unquote(name) if "%" in name else name
    base = Path(raw).name.strip()
    if not base or base in {".", ".."}:
        return "upload.bin"
    cleaned = re.sub(r"[^\w\u4e00-\u9fff._ -]+", "_", base).strip()
    return (cleaned or "upload.bin")[:180]


def _validate_json_file_path(raw_path: str, *, token_file: Path | None = None) -> Path:
    """Validate a JSON-supplied `file_path`, rejecting traversal and sensitive/non-regular files."""
    cleaned = (raw_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise UIQueueError("bad_request", "Invalid file_path")

    # Reject explicit path traversal segments in both POSIX and Windows separators
    raw_parts = re.split(r"[\\/]+", cleaned)
    if ".." in raw_parts:
        raise UIQueueError("bad_request", f"Path traversal is not allowed in file_path: {cleaned!r}")

    norm_raw = cleaned.replace("\\", "/")
    if norm_raw in _FORBIDDEN_EXACT_PATHS or any(norm_raw.startswith(p) for p in _FORBIDDEN_FILE_PREFIXES):
        raise UIQueueError("bad_request", f"Access to sensitive system path is forbidden: {cleaned!r}")

    candidate = Path(cleaned)
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise UIQueueError("bad_request", f"Invalid file_path: {exc}") from exc

    resolved_posix = resolved.as_posix()
    if resolved_posix in _FORBIDDEN_EXACT_PATHS or any(
        resolved_posix.startswith(p) for p in _FORBIDDEN_FILE_PREFIXES
    ):
        raise UIQueueError("bad_request", f"Access to sensitive system path is forbidden: {cleaned!r}")

    if token_file is not None:
        with contextlib.suppress(OSError):
            if resolved == token_file.resolve():
                raise UIQueueError("bad_request", "Access to bearer token file is forbidden")

    if resolved.exists():
        try:
            st = resolved.stat()
        except OSError as exc:
            raise UIQueueError("bad_request", f"Cannot inspect file_path: {exc}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise UIQueueError("bad_request", f"file_path must reference a regular file: {cleaned!r}")

    return resolved


@dataclass
class _StagedFile:
    field_name: str
    path: Path
    original_filename: str
    content_type: str


@dataclass
class _StagedMultipart:
    temp_dir: Path
    fields: dict[str, str] = field(default_factory=dict)
    files: list[_StagedFile] = field(default_factory=list)
    retained: bool = False


def _is_pending_svr_id(raw: Any) -> bool:
    s = "" if raw is None else str(raw).strip()
    return not s or s == "0"


def _extract_pending_outbound_local_ids(result: dict[str, Any]) -> list[int]:
    """Return positive `local_id`s whose `svr_id` is still empty/0 (WeChat upload still in progress)."""
    pending: list[int] = []
    items = result.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            if _is_pending_svr_id(item.get("svr_id")):
                try:
                    lid = int(item.get("local_id") or 0)
                except (TypeError, ValueError):
                    lid = 0
                if lid > 0:
                    pending.append(lid)
        return pending

    if _is_pending_svr_id(result.get("svr_id")):
        try:
            lid = int(result.get("local_id") or 0)
        except (TypeError, ValueError):
            lid = 0
        if lid > 0:
            pending.append(lid)
    return pending


class WeChatdServer:
    """Internal REST + SSE daemon serving tg-bridge over Unix Socket (or TCP in tests)."""

    def __init__(
        self,
        *,
        token: str,
        watcher: Any,
        ui_queue: UIQueue,
        atspi: AtspiBackend,
        supervisor: Any | None = None,
        sock_path: Path | str | None = None,
        host: str | None = None,
        port: int | None = None,
        staging_dir: Path | str = "/run/wxbridge/staging",
        token_file: Path | str | None = None,
        keepalive_interval: float = 15.0,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        outbound_staging_poll_sec: float = 2.0,
        outbound_staging_grace_sec: float = 2.0,
        outbound_staging_ttl_sec: float = 1800.0,
    ) -> None:
        if not token:
            raise ValueError("Bearer token must be non-empty")
        self._token = token
        self._watcher = watcher
        self._ui_queue = ui_queue
        self._atspi = atspi
        self._supervisor = supervisor
        set_ch_hooks = getattr(self._watcher, "set_channels_recovery_hooks", None)
        if callable(set_ch_hooks):
            pid_hook = (
                (lambda: getattr(self._supervisor, "wechat_pid", None))
                if (self._supervisor is not None and getattr(self._watcher, "_wechat_pid_fn", None) is None)
                else None
            )
            ui_hook = (
                getattr(self._ui_queue, "recover_channels_decode_key", None)
                if getattr(self._watcher, "_channels_ui_key_recover_fn", None) is None
                else None
            )
            moments_ui_hook = (
                getattr(self._ui_queue, "recover_moment_channels_decode_key", None)
                if getattr(self._watcher, "_moments_channels_ui_key_recover_fn", None) is None
                else None
            )
            if pid_hook is not None or ui_hook is not None or moments_ui_hook is not None:
                set_ch_hooks(
                    wechat_pid_fn=pid_hook,
                    ui_recover_fn=ui_hook,
                    moments_ui_recover_fn=moments_ui_hook,
                )
        self.sock_path = Path(sock_path) if sock_path is not None else None
        self.host = host
        self.port = port
        self.staging_dir = Path(staging_dir)
        self._token_file = Path(token_file) if token_file is not None else Path("/run/wxbridge/token")
        self._keepalive_interval = keepalive_interval
        self._status_provider = status_provider
        self._started_at = time.monotonic()
        self._shutdown_event = asyncio.Event()
        self._cached_atspi_root: Any = None
        self._cached_atspi_at: float = 0.0
        self._daemon_atspi_pushed_at: float = 0.0
        self._history_hydrate_inflight: dict[str, asyncio.Task[None]] = {}
        self._history_hydrated_at: OrderedDict[str, float] = OrderedDict()
        self._outbound_staging_poll_sec = max(0.01, float(outbound_staging_poll_sec))
        self._outbound_staging_grace_sec = max(0.0, float(outbound_staging_grace_sec))
        self._outbound_staging_ttl_sec = max(0.05, float(outbound_staging_ttl_sec))
        self._outbound_staging_tasks: set[asyncio.Task[None]] = set()
        self._outbound_staging_dirs: set[Path] = set()

        self.app = self._build_app()
        self._runner: web.AppRunner | None = None
        self._site: web.BaseSite | None = None
        self.bound_port: int | None = None

    def _build_app(self) -> web.Application:
        app = web.Application(
            middlewares=[self._auth_and_error_middleware],
            client_max_size=256 * 1024 * 1024,
        )
        app.router.add_get("/v1/status", self._handle_status)
        app.router.add_post("/v1/auth/login", self._handle_auth_login)
        app.router.add_get("/v1/auth/screen", self._handle_auth_screen)
        app.router.add_get("/v1/events", self._handle_events)
        app.router.add_get("/v1/contacts", self._handle_contacts)
        app.router.add_get("/v1/contact-labels", self._handle_contact_labels)
        app.router.add_get("/v1/friends/requests", self._handle_friend_requests)
        app.router.add_get("/v1/groups/{room_id}/members", self._handle_group_members)
        app.router.add_get("/v1/avatars/{wx_id}", self._handle_avatar)
        app.router.add_get("/v1/media/{msg_uid}", self._handle_media)
        app.router.add_post("/v1/media/{msg_uid}/fetch", self._handle_media_fetch)
        app.router.add_get("/v1/channels/{msg_uid}/media/{index}", self._handle_channels_media)
        app.router.add_get("/v1/history/{msg_uid}/items/{item_id}/media", self._handle_history_item_media)
        app.router.add_get("/v1/messages/item", self._handle_get_message_item)
        app.router.add_post("/v1/send/text", self._handle_send_text)
        app.router.add_post("/v1/send/media", self._handle_send_media)
        app.router.add_post("/v1/send/media_batch", self._handle_send_media_batch)
        app.router.add_post("/v1/send/voice", self._handle_send_voice)
        app.router.add_post("/v1/pay/claim", self._handle_pay_claim)
        app.router.add_post("/v1/friends/accept", self._handle_friends_accept)
        app.router.add_post("/v1/pat", self._handle_pat)
        app.router.add_post("/v1/replace_text", self._handle_replace_text)
        app.router.add_post("/v1/revoke", self._handle_revoke)
        app.router.add_post("/v1/forward/native", self._handle_forward_native)
        app.router.add_get("/v1/moments", self._handle_moments_list)
        app.router.add_post("/v1/moments", self._handle_moments_publish)
        app.router.add_get("/v1/moments/status", self._handle_moments_status)
        app.router.add_post("/v1/moments/read", self._handle_moments_read)
        app.router.add_get("/v1/moments/cover", self._handle_moments_cover)
        app.router.add_post("/v1/moments/uploads", self._handle_moments_upload)
        app.router.add_get("/v1/moments/{moment_id}", self._handle_moment_detail)
        app.router.add_post("/v1/moments/{moment_id}/like", self._handle_moment_like)
        app.router.add_delete("/v1/moments/{moment_id}/like", self._handle_moment_unlike)
        app.router.add_post("/v1/moments/{moment_id}/comments", self._handle_moment_comment)
        app.router.add_get("/v1/moments/{moment_id}/media/{index}", self._handle_moment_media)
        app.router.add_get("/v1/moment-notices", self._handle_moment_notices)
        app.router.add_post("/v1/moment-notices/read", self._handle_moment_notices_read)
        return app

    @web.middleware
    async def _auth_and_error_middleware(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Any],
    ) -> web.StreamResponse:
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return _error_response("unauthorized", "Missing Bearer authorization token", 401)
        supplied = auth_header[7:].strip()
        if not supplied or not hmac.compare_digest(supplied, self._token):
            return _error_response("unauthorized", "Invalid Bearer authorization token", 401)

        try:
            return await handler(request)
        except UIQueueError as exc:
            return _error_response(exc.code, exc.message, exc.status_code)
        except SnsError as exc:
            return _error_response(exc.code, exc.message, exc.status_code)
        except web.HTTPException:
            raise
        except Exception as exc:
            logger.exception("Unhandled error on %s %s", request.method, request.path)
            return _error_response("internal_error", str(exc), 500)

    def _evaluate_health(self) -> tuple[bool, bool, list[str]]:
        issues: list[str] = []
        wedged_fn = getattr(self._ui_queue, "is_wedged", None)
        ui_wedged = bool(wedged_fn()) if callable(wedged_fn) else False
        if ui_wedged:
            issues.append("ui_queue_wedged")

        sup_health_fn = getattr(self._supervisor, "is_healthy", None)
        if callable(sup_health_fn):
            sup_ok, sup_reasons = sup_health_fn()
            if not sup_ok:
                issues.extend(str(r) for r in (sup_reasons or ["supervisor_unhealthy"]))

        return (len(issues) == 0), ui_wedged, issues

    def _build_status_payload(self, root: Any, wechat_running: bool) -> dict[str, Any]:
        sup = self._supervisor
        wechat_pid = getattr(sup, "wechat_pid", None) if sup is not None else None
        login_state = detect_login_state(root, wechat_running)
        logout_reason = detect_logout_reason(root)
        healthy, ui_wedged, health_issues = self._evaluate_health()

        return {
            "ok": True,
            "healthy": healthy,
            "ui_wedged": ui_wedged,
            "health_issues": health_issues,
            "wechat_pid": wechat_pid,
            "login_state": login_state,
            "logout_reason": logout_reason,
            "wxid": str(getattr(self._watcher, "self_wxid", "") or ""),
            "nickname": str(getattr(self._watcher, "self_nickname", "") or ""),
            "db_ready": bool(getattr(self._watcher, "is_ready", False)),
            "ui_queue_depth": self._ui_queue.queue_depth,
            "virtual_mic_ready": bool(getattr(sup, "virtual_mic_ready", False)) if sup is not None else False,
            "vnc_listen": str(getattr(sup, "vnc_listen", "127.0.0.1:6080")) if sup is not None else "127.0.0.1:6080",
            "novnc_token": str(getattr(sup, "novnc_token", "") or "") if sup is not None else "",
            "proxy_mode": str(getattr(sup, "proxy_mode", "direct")) if sup is not None else "direct",
            "uptime_sec": (
                float(getattr(sup, "uptime_sec", 0.0))
                if sup is not None
                else round(max(0.0, time.monotonic() - self._started_at), 2)
            ),
        }

    def update_cached_atspi_root(self, root: Any) -> None:
        """Update cached AT-SPI workspace snapshot from background auth poller."""
        now = time.monotonic()
        self._cached_atspi_root = root
        self._cached_atspi_at = now
        self._daemon_atspi_pushed_at = now

    def _compute_status(self) -> dict[str, Any]:
        if self._status_provider is not None:
            return self._status_provider()
        sup = self._supervisor
        wechat_pid = getattr(sup, "wechat_pid", None) if sup is not None else None
        wechat_running = bool(getattr(sup, "is_wechat_running", wechat_pid is not None)) if sup is not None else True
        if not wechat_running:
            root = None
        elif self._ui_queue.queue_depth > 0:
            root = self._cached_atspi_root or getattr(self._ui_queue, "last_root", None)
        else:
            root = self._atspi.get_wechat_root()
            self._cached_atspi_root = root
            self._cached_atspi_at = time.monotonic()
        return self._build_status_payload(root, wechat_running)

    async def _compute_status_async(self) -> dict[str, Any]:
        if self._status_provider is not None:
            return await asyncio.to_thread(self._status_provider)
        sup = self._supervisor
        wechat_pid = getattr(sup, "wechat_pid", None) if sup is not None else None
        wechat_running = bool(getattr(sup, "is_wechat_running", wechat_pid is not None)) if sup is not None else True
        now = time.monotonic()
        if not wechat_running:
            root = None
        elif self._ui_queue.queue_depth > 0:
            root = self._cached_atspi_root or getattr(self._ui_queue, "last_root", None)
        elif self._daemon_atspi_pushed_at > 0 and (now - self._daemon_atspi_pushed_at) < 3.0:
            root = self._cached_atspi_root
        else:
            root = await async_get_chat_workspace_root(
                self._atspi,
                include_messages=False,
                include_chats_list=False,
            )
            self._cached_atspi_root = root
            self._cached_atspi_at = time.monotonic()
        return await asyncio.to_thread(self._build_status_payload, root, wechat_running)

    async def _handle_status(self, _request: web.Request) -> web.Response:
        payload = await self._compute_status_async()
        status_code = 200 if payload.get("healthy", True) else 503
        return web.json_response(payload, status=status_code)

    async def _handle_auth_login(self, request: web.Request) -> web.Response:
        allow_qr = True
        force_qr = False
        if request.can_read_body:
            raw = await request.read()
            if raw.strip():
                try:
                    body = json.loads(raw)
                except ValueError:
                    return _error_response("bad_request", "Request body must be valid JSON", 400)
                if not isinstance(body, dict):
                    return _error_response("bad_request", "JSON body must be an object", 400)
                allow_qr = bool(body.get("allow_qr", True))
                force_qr = bool(body.get("force_qr", False))
        result = await self._ui_queue.trigger_login_action(allow_qr=allow_qr, force_qr=force_qr)
        return web.json_response(result)

    async def _handle_auth_screen(self, _request: web.Request) -> web.Response:
        png_bytes = await self._ui_queue.capture_screen()
        return web.Response(body=png_bytes, content_type="image/png")

    async def _handle_events(self, request: web.Request) -> web.StreamResponse:
        raw_after = request.query.get("after")
        if raw_after is None:
            raw_after = request.headers.get("Last-Event-ID", "0")
        try:
            cursor = int(raw_after)
            if cursor < 0:
                raise ValueError("after must be >= 0")
        except ValueError:
            return _error_response("bad_request", f"Invalid after cursor: {raw_after!r}", 400)

        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await resp.prepare(request)

        try:
            backlog = await asyncio.to_thread(self._watcher.get_events_after, cursor, limit=200)
            for evt in backlog:
                await resp.write(_format_sse_event(evt))
                cursor = max(cursor, int(evt["id"]))

            while not self._shutdown_event.is_set():
                wait_task = asyncio.create_task(
                    self._watcher.wait_for_events(cursor, timeout=self._keepalive_interval)
                )
                stop_task = asyncio.create_task(self._shutdown_event.wait())
                done, pending = await asyncio.wait(
                    {wait_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

                if stop_task in done and self._shutdown_event.is_set():
                    break

                events = wait_task.result() if wait_task in done else []
                if events:
                    for evt in events:
                        await resp.write(_format_sse_event(evt))
                        cursor = max(cursor, int(evt["id"]))
                else:
                    await resp.write(b": keepalive\n\n")
        except (ConnectionResetError, asyncio.CancelledError, BrokenPipeError):
            pass
        finally:
            with contextlib.suppress(Exception):
                await resp.write_eof()

        return resp

    async def _handle_contacts(self, _request: web.Request) -> web.Response:
        contacts = await asyncio.to_thread(self._watcher.get_contacts)
        return web.json_response({"ok": True, "contacts": contacts})

    async def _handle_contact_labels(self, _request: web.Request) -> web.Response:
        fn = getattr(self._watcher, "get_contact_labels", None)
        labels = await asyncio.to_thread(fn) if callable(fn) else []
        return web.json_response({"ok": True, "labels": list(labels)})

    async def _handle_friend_requests(self, request: web.Request) -> web.Response:
        raw_lim = (request.query.get("limit") or "100").strip()
        try:
            lim = max(1, min(int(raw_lim), 500))
        except ValueError:
            lim = 100
        fn = getattr(self._watcher, "list_friend_requests", None)
        items = await asyncio.to_thread(fn, limit=lim) if callable(fn) else []
        return web.json_response({"ok": True, "requests": list(items)})

    async def _handle_group_members(self, request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        info = await asyncio.to_thread(self._watcher.get_group_members, room_id)
        if info is None:
            return _error_response("not_found", f"Group {room_id!r} not found", 404)
        payload: dict[str, Any] = {
            "ok": True,
            "room_id": str(info.get("room_id", room_id)),
            "title": str(info.get("title", "")),
            "members": list(info.get("members", [])),
        }
        if info.get("owner"):
            payload["owner"] = str(info["owner"])
        if info.get("announcement"):
            payload["announcement"] = str(info["announcement"])
        return web.json_response(payload)

    async def _handle_avatar(self, request: web.Request) -> web.Response:
        wx_id = request.match_info["wx_id"]
        avatar_fn = getattr(self._watcher, "get_avatar", None)
        if inspect.iscoroutinefunction(avatar_fn):
            result = await avatar_fn(wx_id)
        else:
            result = await asyncio.to_thread(self._watcher.get_avatar, wx_id)
        if result is None:
            return _error_response("not_found", f"Avatar for {wx_id!r} not found", 404)
        raw_bytes, mime = result
        return web.Response(body=raw_bytes, content_type=mime or "image/jpeg")

    async def _handle_get_message_item(self, request: web.Request) -> web.Response:
        thread_id = (request.query.get("thread_id") or "").strip()
        msg_uid = (request.query.get("msg_uid") or "").strip()
        svr_id = (request.query.get("svr_id") or "").strip()
        if not thread_id or (not msg_uid and not svr_id):
            return _error_response("bad_request", "thread_id and (msg_uid or svr_id) are required", 400)
        fn = getattr(self._watcher, "get_message_item", None)
        if not callable(fn):
            return _error_response("not_found", "Message item lookup unavailable", 404)
        item = await asyncio.to_thread(fn, thread_id, msg_uid=msg_uid, svr_id=svr_id)
        if item is None:
            return _error_response("not_found", f"Message not found: {msg_uid or svr_id}", 404)
        return web.json_response({"ok": True, "item": item})

    async def _handle_media(self, request: web.Request) -> web.StreamResponse:
        msg_uid = request.match_info["msg_uid"]
        tier = request.query.get("tier", "full").strip().lower()
        if tier not in {"thumb", "full"}:
            return _error_response("bad_request", f"Invalid tier {tier!r}; expected 'thumb' or 'full'", 400)

        info = await asyncio.to_thread(self._watcher.resolve_media, msg_uid, tier=tier)
        if info is None:
            return _error_response("media_not_found", f"Media not found for {msg_uid!r} (tier={tier})", 404)
        return await self._serve_resolved_media(request, info, label=msg_uid)

    async def _handle_channels_media(self, request: web.Request) -> web.StreamResponse:
        msg_uid = (request.match_info.get("msg_uid") or "").strip()
        idx_s = (request.match_info.get("index") or "").strip()
        if not msg_uid or not idx_s.isdigit():
            return _error_response("bad_request", "Valid msg_uid and integer media index are required", 400)
        tier = (request.query.get("tier") or "full").strip().lower()
        if tier not in {"thumb", "full"}:
            return _error_response("bad_request", f"Invalid tier {tier!r}; expected 'thumb' or 'full'", 400)
        fn = getattr(self._watcher, "resolve_channels_media", None)
        if not callable(fn):
            return _error_response("media_not_found", "Channels media resolver unavailable", 404)
        if inspect.iscoroutinefunction(fn):
            info = await fn(msg_uid, int(idx_s), tier=tier)
        else:
            info = await asyncio.to_thread(fn, msg_uid, int(idx_s), tier=tier)
        if info is None:
            return _error_response(
                "media_not_found",
                f"Channels media not found for {msg_uid!r}[{idx_s}] (tier={tier})",
                404,
            )
        return await self._serve_resolved_media(request, info, label=f"{msg_uid}[{idx_s}]")

    async def _handle_media_fetch(self, request: web.Request) -> web.Response:
        msg_uid = (request.match_info.get("msg_uid") or "").strip()
        body = await self._read_optional_json_dict(request)
        thread_id = str(body.get("thread_id") or "").strip()
        if not thread_id and ":" in msg_uid:
            thread_id = msg_uid.rpartition(":")[0]
        svr_id = str(body.get("svr_id") or "").strip()
        raw_timeout = body.get("timeout")
        wait_timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) and raw_timeout > 0 else 120.0

        t_start = time.monotonic()
        trig = await self._ui_queue.trigger_media_download(
            thread_id=thread_id,
            msg_uid=msg_uid,
            svr_id=svr_id,
        )
        effective_uid = str(trig.get("msg_uid") or msg_uid)

        wait_fn = getattr(self._watcher, "wait_for_media_landing", None)
        if not callable(wait_fn):
            return _error_response("db_not_ready", "DBWatcher does not support media landing polling", 503)

        already_ready = bool(trig.get("already_ready", False))
        ui_triggered = bool(trig.get("triggered", False))
        trig_msg_type = str(trig.get("msg_type") or "").strip().lower()
        baseline_size = int(trig.get("baseline_size") or 0)
        immediate_after_size = int(trig.get("immediate_after_size") or baseline_size)
        trigger_method = str(
            trig.get("trigger_method")
            or ("already_ready" if already_ready else ("context_menu_button" if ui_triggered else "none"))
        )
        button_clicked = bool(trig["button_clicked"]) if "button_clicked" in trig else ui_triggered
        immediate_changed = bool(trig.get("immediate_file_changed", False))

        accepts_require_original = False
        accepts_min_better = False
        try:
            sig_params = inspect.signature(wait_fn).parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
            accepts_require_original = accepts_var_kw or "require_original" in sig_params
            accepts_min_better = accepts_var_kw or "min_better_than_size" in sig_params
        except (TypeError, ValueError):
            pass

        def _make_wait_kw(t_sec: float, *, req_orig: bool) -> dict[str, Any]:
            kw: dict[str, Any] = {
                "msg_uid": effective_uid,
                "svr_id": svr_id,
                "timeout": max(0.0, float(t_sec)),
            }
            if accepts_require_original:
                kw["require_original"] = req_orig
            if accepts_min_better:
                kw["min_better_than_size"] = baseline_size
            return kw

        download_started = button_clicked or immediate_changed
        untriggered_reason = ""

        if already_ready:
            download_started = False
            info = await wait_fn(thread_id, **_make_wait_kw(0.0, req_orig=False))
        elif trig_msg_type in {"video", "file"} and ui_triggered:
            # Left-clicking a WeChat video/file bubble IS the native download trigger (often with no AT-SPI menu item):
            # wait past 2.0s for CDN bytes to land, extending up to `wait_timeout` while bytes grow on disk.
            preview_was_open = bool(trig.get("preview_opened", False))
            initial_stream_wait = wait_timeout if (button_clicked or preview_was_open) else min(wait_timeout, 30.0)
            try:
                info = await wait_fn(thread_id, **_make_wait_kw(initial_stream_wait, req_orig=False))
                prev_sz = max(baseline_size, immediate_after_size)
                landed_size = int((info or {}).get("size") or 0)
                while landed_size > prev_sz and (time.monotonic() - t_start) < wait_timeout:
                    media_decl = int((info or {}).get("declared_size") or 0)
                    if media_decl <= 0 or landed_size >= int(media_decl * 0.95):
                        break
                    prev_sz = landed_size
                    rem_budget = max(0.0, wait_timeout - (time.monotonic() - t_start))
                    if rem_budget <= 0:
                        break
                    info = await wait_fn(thread_id, **_make_wait_kw(min(15.0, rem_budget), req_orig=False))
                    landed_size = int((info or {}).get("size") or 0)
            finally:
                if trig_msg_type == "video" or preview_was_open:
                    dismiss_fn = getattr(self._ui_queue, "dismiss_media_preview_window", None)
                    if callable(dismiss_fn):
                        with contextlib.suppress(Exception):
                            await dismiss_fn()
            landed_size = int((info or {}).get("size") or 0)
            download_started = landed_size > baseline_size or immediate_changed
            if info is None:
                elapsed_ms = int((time.monotonic() - t_start) * 1000)
                logger.warning(
                    "%s media download did not land: method=%s preview_opened=%s baseline_size=%d elapsed_ms=%d",
                    trig_msg_type.capitalize(),
                    trigger_method,
                    preview_was_open,
                    baseline_size,
                    elapsed_ms,
                )
                if not preview_was_open and not button_clicked:
                    label_zh = "视频" if trig_msg_type == "video" else "文件"
                    return _error_response(
                        "media_download_ui_failed",
                        f"未能在微信界面触发{label_zh}下载（可能已过期或未在可视区加载），请在手机微信查看",
                        422,
                    )
        elif button_clicked:
            info = await wait_fn(thread_id, **_make_wait_kw(wait_timeout, req_orig=True))
        else:
            # No explicit download/"查看原图" button was clicked: probe in short <=2.0s windows and keep
            # waiting ONLY while bytes are actively growing on disk so a finished 0->attach preview fetch
            # returns in ~2s instead of hanging for 45-120s!
            prev_size = max(baseline_size, immediate_after_size)
            probe_timeout = min(wait_timeout, 2.0)
            info = await wait_fn(thread_id, **_make_wait_kw(probe_timeout, req_orig=True))
            landed_size = int((info or {}).get("size") or 0)
            landed_orig = bool((info or {}).get("is_original", False))

            while (
                not landed_orig
                and landed_size > prev_size
                and (time.monotonic() - t_start) < wait_timeout
            ):
                prev_size = landed_size
                rem_budget = max(0.0, wait_timeout - (time.monotonic() - t_start))
                if rem_budget <= 0:
                    break
                info = await wait_fn(thread_id, **_make_wait_kw(min(2.0, rem_budget), req_orig=True))
                landed_size = int((info or {}).get("size") or 0)
                landed_orig = bool((info or {}).get("is_original", False))

            file_grew = landed_size > baseline_size or immediate_changed
            download_started = landed_orig or file_grew
            if not landed_orig:
                untriggered_reason = (
                    "original_button_not_found"
                    if bool(trig.get("preview_opened", False))
                    else "preview_not_opened"
                )
                elapsed_ms = int((time.monotonic() - t_start) * 1000)
                logger.warning(
                    "Media original download not triggered: method=%s reason=%s baseline_size=%d final_size=%d elapsed_ms=%d",
                    trigger_method,
                    untriggered_reason,
                    baseline_size,
                    landed_size,
                    elapsed_ms,
                )
                if info is None:
                    return _error_response(
                        "media_download_ui_failed",
                        "未能在微信界面触发原文件下载（未找到下载/查看原图按钮且本地无新文件写入）",
                        422,
                    )

        if info is None:
            return _error_response(
                "media_download_timeout",
                "等待微信下载原文件落盘超时，请稍后重试或在手机微信查看",
                504,
            )

        final_size = int(info.get("size") or 0)
        final_is_orig = bool(info.get("is_original", True))
        final_quality = str(info.get("quality") or ("original" if final_is_orig else "attach"))
        effective_triggered = bool(ui_triggered and (download_started or final_is_orig or final_size > baseline_size))
        logger.info(
            "Media fetch finished: method=%s triggered=%s is_original=%s quality=%s baseline_size=%d final_size=%d declared_size=%d elapsed_ms=%d",
            trigger_method,
            effective_triggered,
            final_is_orig,
            final_quality,
            baseline_size,
            final_size,
            int(info.get("declared_size") or 0),
            int((time.monotonic() - t_start) * 1000),
        )
        resp_payload: dict[str, Any] = {
            "ok": True,
            "status": "ready" if (final_is_orig or effective_triggered or already_ready) else "partial",
            "msg_uid": effective_uid,
            "triggered": effective_triggered,
            "download_started": download_started,
            "trigger_method": trigger_method,
            "filename": str(info.get("filename") or ""),
            "mime": str(info.get("mime") or "application/octet-stream"),
            "size": final_size,
            "declared_size": int(info.get("declared_size") or 0),
            "quality": final_quality,
            "is_original": final_is_orig,
        }
        if untriggered_reason and not final_is_orig:
            resp_payload["untriggered_reason"] = untriggered_reason
        return web.json_response(resp_payload)

    async def _coalesced_hydrate_history_media(
        self,
        msg_uid: str,
        item_id: str,
        tier: str,
        resolve_fn: Callable[..., Any],
    ) -> None:
        hydrate_fn = getattr(self._ui_queue, "hydrate_chat_history_media", None)
        if not callable(hydrate_fn):
            return
        uid_clean = (msg_uid or "").strip()
        thread_id, sep, local_s = uid_clean.rpartition(":")
        if not sep or not thread_id or not local_s.isdigit():
            return

        now = time.monotonic()
        last_at = self._history_hydrated_at.get(uid_clean)
        if last_at is not None and (now - last_at) < 45.0:
            return

        task = self._history_hydrate_inflight.get(uid_clean)
        if task is None:
            async def _run() -> None:
                try:
                    await hydrate_fn(
                        thread_id,
                        msg_uid=uid_clean,
                        probe_fn=lambda: resolve_fn(uid_clean, item_id, tier=tier),
                    )
                except Exception as exc:
                    logger.debug("Coalesced Chat History UI hydration failed for %s: %s", uid_clean, exc)
                finally:
                    self._history_hydrated_at[uid_clean] = time.monotonic()
                    self._history_hydrated_at.move_to_end(uid_clean)
                    while len(self._history_hydrated_at) > 256:
                        self._history_hydrated_at.popitem(last=False)

            task = asyncio.create_task(_run())
            self._history_hydrate_inflight[uid_clean] = task

            def _cleanup(t: asyncio.Task[None], key: str = uid_clean) -> None:
                if self._history_hydrate_inflight.get(key) is t:
                    self._history_hydrate_inflight.pop(key, None)
                if not t.cancelled():
                    with contextlib.suppress(BaseException):
                        t.exception()

            task.add_done_callback(_cleanup)

        await asyncio.shield(task)

    async def _handle_history_item_media(self, request: web.Request) -> web.StreamResponse:
        msg_uid = request.match_info["msg_uid"]
        item_id = request.match_info["item_id"]
        tier = request.query.get("tier", "full").strip().lower()
        if tier not in {"thumb", "full"}:
            return _error_response("bad_request", f"Invalid tier {tier!r}; expected 'thumb' or 'full'", 400)
        fn = getattr(self._watcher, "resolve_history_item_media", None)
        if not callable(fn):
            return _error_response("media_not_found", "History item media resolver unavailable", 404)
        info = await asyncio.to_thread(fn, msg_uid, item_id, tier=tier)
        if info is None:
            await self._coalesced_hydrate_history_media(msg_uid, item_id, tier, fn)
            info = await asyncio.to_thread(fn, msg_uid, item_id, tier=tier)
        if info is None:
            return _error_response(
                "media_not_found",
                f"History item media not found for {msg_uid!r}/{item_id!r} (tier={tier})",
                404,
            )
        return await self._serve_resolved_media(request, info, label=f"{msg_uid}/{item_id}")

    async def _serve_resolved_media(
        self,
        request: web.Request,
        info: dict[str, Any],
        *,
        label: str,
    ) -> web.StreamResponse:
        raw_path = info.get("path")
        if not raw_path:
            return _error_response("media_not_found", f"No media file path for {label!r}", 404)
        file_path = Path(raw_path)
        if not await asyncio.to_thread(file_path.is_file):
            return _error_response("media_not_found", f"Media file missing on disk: {file_path.name}", 404)

        is_dat = bool(info.get("is_dat", False))
        xor_key = info.get("xor_key")
        aes_key = info.get("aes_key")
        range_header = request.headers.get("Range")

        if is_dat:
            from wechat_box.dat_decrypt import stream_decrypted_dat

            def _pick_dat_mime(info_mime: str | None, detected: str | None) -> str:
                if detected and detected != "application/octet-stream":
                    return detected
                return info_mime or detected or "application/octet-stream"

            def _probe_dat() -> tuple[int, str]:
                probe_iter, sz, det = stream_decrypted_dat(
                    file_path, start=0, end=0, xor_key=xor_key, aes_key=aes_key
                )
                for _ in probe_iter:
                    break
                return sz, det

            if range_header:
                total_size = 0
                try:
                    total_size, _ = await asyncio.to_thread(_probe_dat)
                    start, end = _parse_single_range(range_header, total_size)  # type: ignore[misc]
                except ValueError as exc:
                    if "out of bounds" in str(exc) or "empty resource" in str(exc) or "Zero suffix" in str(exc):
                        return web.Response(
                            status=416,
                            headers={"Content-Range": f"bytes */{total_size}"},
                        )
                    return _error_response("bad_request", str(exc), 400)

                chunk_iter, total_size, detected_mime = await asyncio.to_thread(
                    stream_decrypted_dat,
                    file_path,
                    start=start,
                    end=end,
                    xor_key=xor_key,
                    aes_key=aes_key,
                )
                mime = _pick_dat_mime(info.get("mime"), detected_mime)
                return await self._stream_chunks(
                    request,
                    chunk_iter,
                    status=206,
                    mime=mime,
                    content_length=end - start + 1,
                    content_range=f"bytes {start}-{end}/{total_size}",
                )

            chunk_iter, total_size, detected_mime = await asyncio.to_thread(
                stream_decrypted_dat,
                file_path,
                start=0,
                end=None,
                xor_key=xor_key,
                aes_key=aes_key,
            )
            mime = _pick_dat_mime(info.get("mime"), detected_mime)
            return await self._stream_chunks(
                request,
                chunk_iter,
                status=200,
                mime=mime,
                content_length=total_size,
            )

        st = await asyncio.to_thread(file_path.stat)
        total_size = st.st_size
        guessed_mime, _ = mimetypes.guess_type(str(file_path))
        mime = info.get("mime") or guessed_mime or "application/octet-stream"

        if range_header:
            try:
                start, end = _parse_single_range(range_header, total_size)  # type: ignore[misc]
            except ValueError as exc:
                if "out of bounds" in str(exc) or "empty resource" in str(exc) or "Zero suffix" in str(exc):
                    return web.Response(status=416, headers={"Content-Range": f"bytes */{total_size}"})
                return _error_response("bad_request", str(exc), 400)

            return await self._stream_chunks(
                request,
                _iter_file_range(file_path, start, end),
                status=206,
                mime=mime,
                content_length=end - start + 1,
                content_range=f"bytes {start}-{end}/{total_size}",
            )

        return await self._stream_chunks(
            request,
            _iter_file_range(file_path, 0, total_size - 1) if total_size > 0 else iter(()),
            status=200,
            mime=mime,
            content_length=total_size,
        )

    async def _stream_chunks(
        self,
        request: web.Request,
        chunks: Iterator[bytes] | AsyncIterator[bytes],
        *,
        status: int,
        mime: str,
        content_length: int,
        content_range: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> web.StreamResponse:
        headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            "Content-Type": mime,
            "Content-Length": str(content_length),
        }
        if content_range is not None:
            headers["Content-Range"] = content_range
        if extra_headers:
            headers.update(extra_headers)

        resp = web.StreamResponse(status=status, headers=headers)
        await resp.prepare(request)
        if isinstance(chunks, AsyncIterator):
            async for chunk in chunks:
                if chunk:
                    await resp.write(chunk)
        else:
            async for chunk in _iter_sync_in_thread(chunks):
                await resp.write(chunk)
        await resp.write_eof()
        return resp

    # ------------------------------------------------------------------
    # Shared async multipart staging helper
    # ------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _stage_multipart(
        self,
        request: web.Request,
        *,
        prefix: str,
        file_fields: Callable[[str], bool],
        default_filename: str = "upload.bin",
        slot_subdirs: bool = False,
    ) -> AsyncIterator[_StagedMultipart]:
        """Stream multipart/form-data fields and file uploads into an auto-cleaned staging dir."""
        await asyncio.to_thread(self.staging_dir.mkdir, parents=True, exist_ok=True)
        temp_dir = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix=prefix, dir=str(self.staging_dir)))
        staged = _StagedMultipart(temp_dir=temp_dir)
        try:
            reader = await request.multipart()
            seq = 0
            while True:
                part = await reader.next()
                if part is None:
                    break
                field_name = part.name or ""
                if file_fields(field_name):
                    orig_name = part.filename or default_filename
                    safe_name = _sanitize_filename(orig_name)
                    if slot_subdirs:
                        dest_dir = temp_dir / f"{seq:03d}"
                        await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)
                        dest = dest_dir / safe_name
                    else:
                        dest = temp_dir / safe_name
                        if dest.exists():
                            dest = temp_dir / f"{seq:03d}_{safe_name}"
                    seq += 1
                    fh = await asyncio.to_thread(dest.open, "wb")
                    try:
                        while True:
                            chunk = await part.read_chunk(65536)
                            if not chunk:
                                break
                            await asyncio.to_thread(fh.write, chunk)
                    finally:
                        await asyncio.to_thread(fh.close)
                    staged.files.append(
                        _StagedFile(
                            field_name=field_name,
                            path=dest,
                            original_filename=orig_name,
                            content_type=str(part.headers.get("Content-Type") or ""),
                        )
                    )
                else:
                    staged.fields[field_name] = await part.text()
            yield staged
        finally:
            if not staged.retained:
                await asyncio.to_thread(shutil.rmtree, temp_dir, True)

    def _is_within_staging_dir(self, path: Path) -> bool:
        try:
            staging_root = self.staging_dir.resolve()
            resolved = path.resolve()
            resolved.relative_to(staging_root)
            return resolved != staging_root
        except (OSError, ValueError):
            return False

    def _adopt_staged_files_sync(
        self,
        paths: Sequence[Path],
        *,
        slot_subdirs: bool = False,
    ) -> tuple[Path | None, list[Path]]:
        """Atomically move files located inside `self.staging_dir` into a wechatd-owned `wxout_*` dir.

        Files outside `self.staging_dir` (caller-owned paths) are returned untouched.
        """
        adopt_indices = [
            idx for idx, p in enumerate(paths) if self._is_within_staging_dir(p) and p.is_file()
        ]
        if not adopt_indices:
            return None, list(paths)

        self.staging_dir.mkdir(parents=True, exist_ok=True)
        adopted_dir = self.staging_dir / f"wxout_{secrets.token_hex(8)}"
        adopted_dir.mkdir(parents=True, exist_ok=True)
        out_paths = list(paths)
        try:
            for idx in adopt_indices:
                src = paths[idx]
                if slot_subdirs:
                    slot = adopted_dir / f"{idx:03d}"
                    slot.mkdir(parents=True, exist_ok=True)
                    dest = slot / src.name
                else:
                    dest = adopted_dir / src.name
                try:
                    os.replace(src, dest)
                except OSError:
                    shutil.copy2(src, dest)
                out_paths[idx] = dest
            return adopted_dir, out_paths
        except BaseException:
            shutil.rmtree(adopted_dir, ignore_errors=True)
            raise

    async def _adopt_staged_files_if_inside_staging(
        self,
        paths: Sequence[Path],
        *,
        slot_subdirs: bool = False,
    ) -> tuple[Path | None, list[Path]]:
        return await asyncio.to_thread(self._adopt_staged_files_sync, paths, slot_subdirs=slot_subdirs)

    def _schedule_outbound_staging_cleanup(
        self,
        stage_dir: Path,
        thread_id: str,
        pending_local_ids: list[int],
    ) -> None:
        self._outbound_staging_dirs.add(stage_dir)
        logger.info(
            "Retaining staged outbound media %s while WeChat uploads (thread=%s local_ids=%s)",
            stage_dir.name,
            thread_id,
            pending_local_ids,
        )
        task = asyncio.create_task(
            self._watch_and_cleanup_outbound_staging(stage_dir, thread_id, pending_local_ids),
            name=f"wxout-cleanup-{stage_dir.name}",
        )
        self._outbound_staging_tasks.add(task)

    async def _finalize_outbound_staging(
        self,
        stage_dir: Path | None,
        *,
        thread_id: str,
        result: dict[str, Any],
    ) -> None:
        if stage_dir is None:
            return
        pending = _extract_pending_outbound_local_ids(result)
        if not pending:
            await asyncio.to_thread(shutil.rmtree, stage_dir, True)
            return
        self._schedule_outbound_staging_cleanup(stage_dir, thread_id, pending)

    async def _watch_and_cleanup_outbound_staging(
        self,
        stage_dir: Path,
        thread_id: str,
        pending_local_ids: list[int],
    ) -> None:
        query_fn = getattr(self._watcher, "query_outbound_server_id", None)
        remaining = set(pending_local_ids)
        deadline = time.monotonic() + self._outbound_staging_ttl_sec
        completed_all = False
        try:
            while remaining and not self._shutdown_event.is_set():
                if time.monotonic() >= deadline:
                    logger.warning(
                        "Outbound staged media retention TTL expired (%.0fs); cleaning up %s (thread=%s pending=%s)",
                        self._outbound_staging_ttl_sec,
                        stage_dir.name,
                        thread_id,
                        sorted(remaining),
                    )
                    break

                if callable(query_fn):
                    done_now: list[int] = []
                    for lid in list(remaining):
                        try:
                            state = await asyncio.to_thread(query_fn, thread_id, lid)
                        except Exception:
                            state = ""
                        if state is None or (isinstance(state, str) and not _is_pending_svr_id(state)):
                            done_now.append(lid)
                    for lid in done_now:
                        remaining.discard(lid)
                    if not remaining:
                        completed_all = True
                        break

                sleep_s = min(self._outbound_staging_poll_sec, max(0.01, deadline - time.monotonic()))
                try:
                    await asyncio.wait_for(self._shutdown_event.wait(), timeout=sleep_s)
                except TimeoutError:
                    pass

            if completed_all and self._outbound_staging_grace_sec > 0 and not self._shutdown_event.is_set():
                try:
                    await asyncio.wait_for(
                        self._shutdown_event.wait(),
                        timeout=self._outbound_staging_grace_sec,
                    )
                except TimeoutError:
                    pass
        finally:
            await asyncio.to_thread(shutil.rmtree, stage_dir, True)
            self._outbound_staging_dirs.discard(stage_dir)
            cur = asyncio.current_task()
            if cur is not None:
                self._outbound_staging_tasks.discard(cur)

    async def _handle_send_text(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be valid JSON", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)

        thread_id = str(body.get("thread_id") or "").strip()
        text = str(body.get("text") or "")
        quote_prefix = str(body.get("quote_prefix") or "")
        reply_msg_uid = str(body.get("reply_msg_uid") or "").strip()
        reply_svr_id = str(body.get("reply_svr_id") or "").strip()
        mentions_raw = body.get("mentions")
        mentions: list[dict[str, str]] | None = None
        if mentions_raw is not None:
            if not isinstance(mentions_raw, list):
                return _error_response("bad_request", "mentions must be a list", 400)
            mentions = [m for m in mentions_raw if isinstance(m, dict)]

        send_kw: dict[str, Any] = {}
        if reply_msg_uid:
            send_kw["reply_msg_uid"] = reply_msg_uid
        if reply_svr_id:
            send_kw["reply_svr_id"] = reply_svr_id

        result = await self._ui_queue.send_text(
            thread_id=thread_id,
            text=text,
            quote_prefix=quote_prefix,
            mentions=mentions,
            **send_kw,
        )
        return web.json_response(result)

    async def _handle_send_media(self, request: web.Request) -> web.Response:
        content_type = (request.content_type or "").lower()

        if content_type.startswith("multipart/"):
            return await self._handle_send_media_multipart(request)

        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be JSON or multipart/form-data", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)

        thread_id = str(body.get("thread_id") or "").strip()
        kind = str(body.get("kind") or "file").strip()
        file_path_s = str(body.get("file_path") or "").strip()
        caption = str(body.get("caption") or "")
        if not thread_id or not file_path_s:
            return _error_response("bad_request", "thread_id and file_path are required", 400)

        validated = _validate_json_file_path(file_path_s, token_file=self._token_file)
        adopted_dir, adopted_paths = await self._adopt_staged_files_if_inside_staging([validated])
        try:
            result = await self._ui_queue.send_media(
                thread_id=thread_id,
                kind=kind,
                file_path=adopted_paths[0],
                caption=caption,
            )
        except BaseException:
            if adopted_dir is not None:
                await asyncio.to_thread(shutil.rmtree, adopted_dir, True)
            raise
        await self._finalize_outbound_staging(adopted_dir, thread_id=thread_id, result=result)
        return web.json_response(result)

    async def _handle_send_media_multipart(self, request: web.Request) -> web.Response:
        async with self._stage_multipart(
            request,
            prefix="wxup_",
            file_fields=lambda name: name == "file",
            default_filename="upload.bin",
        ) as staged:
            thread_id = staged.fields.get("thread_id", "").strip()
            kind = staged.fields.get("kind", "file").strip() or "file"
            caption = staged.fields.get("caption", "")
            explicit_filename = staged.fields.get("filename", "").strip()

            if not thread_id:
                return _error_response("bad_request", "multipart field 'thread_id' is required", 400)
            if not staged.files or not staged.files[0].path.is_file():
                return _error_response("bad_request", "multipart field 'file' is required", 400)

            temp_file = staged.files[0].path
            if explicit_filename:
                desired_name = _sanitize_filename(explicit_filename)
                if temp_file.name != desired_name:
                    renamed = staged.temp_dir / desired_name
                    await asyncio.to_thread(temp_file.rename, renamed)
                    temp_file = renamed

            result = await self._ui_queue.send_media(
                thread_id=thread_id,
                kind=kind,
                file_path=temp_file,
                caption=caption,
            )
            pending = _extract_pending_outbound_local_ids(result)
            if pending:
                staged.retained = True
                self._schedule_outbound_staging_cleanup(staged.temp_dir, thread_id, pending)
            return web.json_response(result)

    async def _handle_send_media_batch(self, request: web.Request) -> web.Response:
        content_type = (request.content_type or "").lower()
        if content_type.startswith("multipart/"):
            return await self._handle_send_media_batch_multipart(request)

        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be JSON or multipart/form-data", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)

        thread_id = str(body.get("thread_id") or "").strip()
        raw_files = body.get("files")
        if not thread_id or not isinstance(raw_files, list) or not raw_files:
            return _error_response("bad_request", "thread_id and non-empty files list are required", 400)

        paths: list[Path] = []
        for entry in raw_files:
            if isinstance(entry, str):
                fp = entry.strip()
            elif isinstance(entry, dict):
                fp = str(entry.get("file_path") or "").strip()
            else:
                fp = ""
            if not fp:
                return _error_response("bad_request", "Each files entry must specify file_path", 400)
            paths.append(_validate_json_file_path(fp, token_file=self._token_file))

        caption = str(body.get("caption") or "")
        quote_prefix = str(body.get("quote_prefix") or "")
        mentions_raw = body.get("mentions")
        mentions = [m for m in mentions_raw if isinstance(m, dict)] if isinstance(mentions_raw, list) else None

        adopted_dir, adopted_paths = await self._adopt_staged_files_if_inside_staging(paths, slot_subdirs=True)
        try:
            result = await self._ui_queue.send_media_batch(
                thread_id=thread_id,
                file_paths=adopted_paths,
                caption=caption,
                quote_prefix=quote_prefix,
                mentions=mentions,
            )
        except BaseException:
            if adopted_dir is not None:
                await asyncio.to_thread(shutil.rmtree, adopted_dir, True)
            raise
        await self._finalize_outbound_staging(adopted_dir, thread_id=thread_id, result=result)
        return web.json_response(result)

    async def _handle_send_media_batch_multipart(self, request: web.Request) -> web.Response:
        async with self._stage_multipart(
            request,
            prefix="wxbatch_",
            file_fields=lambda name: name.startswith("file"),
            default_filename="item.bin",
            slot_subdirs=True,
        ) as staged:
            meta: dict[str, Any] = {}
            raw_meta = staged.fields.get("meta")
            if raw_meta is not None:
                try:
                    parsed = json.loads(raw_meta)
                    if isinstance(parsed, dict):
                        meta = parsed
                except ValueError:
                    return _error_response("bad_request", "multipart 'meta' must be valid JSON", 400)

            meta_files = meta.get("files") if isinstance(meta.get("files"), list) else []
            ordered: list[tuple[int, Path]] = []
            for seq, sf in enumerate(staged.files):
                idx = seq
                if "_" in sf.field_name:
                    tail = sf.field_name.rsplit("_", 1)[-1]
                    if tail.isdigit():
                        idx = int(tail)
                desired = ""
                if 0 <= idx < len(meta_files) and isinstance(meta_files[idx], dict):
                    desired = str(meta_files[idx].get("filename") or "").strip()
                dest = sf.path
                if desired:
                    safe_desired = _sanitize_filename(desired)
                    if dest.name != safe_desired:
                        renamed = dest.parent / safe_desired
                        await asyncio.to_thread(dest.rename, renamed)
                        dest = renamed
                ordered.append((idx, dest))

            thread_id = str(meta.get("thread_id") or "").strip()
            if not thread_id or not ordered:
                return _error_response("bad_request", "multipart 'meta.thread_id' and file_* parts are required", 400)

            ordered.sort(key=lambda pair: pair[0])
            ordered_paths = [p for _, p in ordered]
            caption = str(meta.get("caption") or "")
            quote_prefix = str(meta.get("quote_prefix") or "")
            mentions_raw = meta.get("mentions")
            mentions = [m for m in mentions_raw if isinstance(m, dict)] if isinstance(mentions_raw, list) else None

            result = await self._ui_queue.send_media_batch(
                thread_id=thread_id,
                file_paths=ordered_paths,
                caption=caption,
                quote_prefix=quote_prefix,
                mentions=mentions,
            )
            pending = _extract_pending_outbound_local_ids(result)
            if pending:
                staged.retained = True
                self._schedule_outbound_staging_cleanup(staged.temp_dir, thread_id, pending)
            return web.json_response(result)

    async def _handle_send_voice(self, request: web.Request) -> web.Response:
        content_type = (request.content_type or "").lower()
        if content_type.startswith("multipart/"):
            return await self._handle_send_voice_multipart(request)

        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be JSON or multipart/form-data", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)

        thread_id = str(body.get("thread_id") or "").strip()
        file_path_s = str(body.get("file_path") or "").strip()
        hold_mode = str(body.get("hold_mode") or "").strip() or None
        if not thread_id or not file_path_s:
            return _error_response("bad_request", "thread_id and file_path are required", 400)

        validated = _validate_json_file_path(file_path_s, token_file=self._token_file)
        result = await self._ui_queue.send_voice(
            thread_id=thread_id,
            wav_path=validated,
            hold_mode=hold_mode,
        )
        return web.json_response(result)

    async def _handle_send_voice_multipart(self, request: web.Request) -> web.Response:
        async with self._stage_multipart(
            request,
            prefix="wxvoice_",
            file_fields=lambda name: name == "file",
            default_filename="voice.wav",
        ) as staged:
            thread_id = staged.fields.get("thread_id", "").strip()
            hold_mode = staged.fields.get("hold_mode", "").strip() or None
            if not thread_id:
                return _error_response("bad_request", "multipart field 'thread_id' is required", 400)
            if not staged.files or not staged.files[0].path.is_file():
                return _error_response("bad_request", "multipart field 'file' is required", 400)

            result = await self._ui_queue.send_voice(
                thread_id=thread_id,
                wav_path=staged.files[0].path,
                hold_mode=hold_mode,
            )
            return web.json_response(result)

    async def _handle_pay_claim(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be valid JSON", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)

        thread_id = str(body.get("thread_id") or "").strip()
        kind = str(body.get("kind") or "").strip()
        svr_id = str(body.get("svr_id") or "").strip()
        raw_hints = body.get("hint_texts")
        hints: list[str] = []
        if isinstance(raw_hints, list):
            hints = [str(x) for x in raw_hints if str(x).strip()]

        result = await self._ui_queue.claim_payment(
            thread_id=thread_id,
            kind=kind,
            svr_id=svr_id,
            hint_texts=hints,
        )
        return web.json_response(result)

    async def _handle_friends_accept(self, request: web.Request) -> web.Response:
        body = await self._read_optional_json_dict(request)
        result = await self._ui_queue.accept_friend_request(
            request_id=str(body.get("request_id") or "").strip(),
            wxid=str(body.get("wxid") or "").strip(),
            nickname=str(body.get("nickname") or "").strip(),
            greeting=str(body.get("greeting") or "").strip(),
            remark=str(body.get("remark") or "").strip(),
        )
        return web.json_response(result)

    async def _handle_pat(self, request: web.Request) -> web.Response:
        body = await self._read_optional_json_dict(request)
        result = await self._ui_queue.pat_message(
            thread_id=str(body.get("thread_id") or "").strip(),
            msg_uid=str(body.get("msg_uid") or "").strip(),
            svr_id=str(body.get("svr_id") or "").strip(),
        )
        return web.json_response(result)

    async def _handle_replace_text(self, request: web.Request) -> web.Response:
        body = await self._read_optional_json_dict(request)
        mentions_raw = body.get("mentions")
        mentions: list[dict[str, str]] | None = None
        if mentions_raw is not None:
            if not isinstance(mentions_raw, list):
                return _error_response("bad_request", "mentions must be a list", 400)
            mentions = [m for m in mentions_raw if isinstance(m, dict)]

        result = await self._ui_queue.replace_text_message(
            thread_id=str(body.get("thread_id") or "").strip(),
            msg_uid=str(body.get("msg_uid") or "").strip(),
            svr_id=str(body.get("svr_id") or "").strip(),
            new_text=str(body.get("text") or ""),
            quote_prefix=str(body.get("quote_prefix") or ""),
            reply_msg_uid=str(body.get("reply_msg_uid") or "").strip(),
            reply_svr_id=str(body.get("reply_svr_id") or "").strip(),
            mentions=mentions,
        )
        return web.json_response(result)

    async def _handle_revoke(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be valid JSON", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)

        thread_id = str(body.get("thread_id") or "").strip()
        msg_uid = str(body.get("msg_uid") or "").strip()
        svr_id = str(body.get("svr_id") or "").strip()
        result = await self._ui_queue.revoke_message(
            thread_id=thread_id,
            msg_uid=msg_uid,
            svr_id=svr_id,
        )
        return web.json_response(result)

    async def _handle_forward_native(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be valid JSON", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)

        src_thread_id = str(body.get("src_thread_id") or "").strip()
        dest_thread_id = str(body.get("dest_thread_id") or "").strip()
        mode = str(body.get("mode") or "combine").strip().lower()
        messages = body.get("messages")
        if not isinstance(messages, list):
            return _error_response("bad_request", "messages must be a non-empty list", 400)

        result = await self._ui_queue.forward_native(
            src_thread_id=src_thread_id,
            dest_thread_id=dest_thread_id,
            messages=messages,
            mode=mode,
        )
        return web.json_response(result)

    async def _read_optional_json_dict(self, request: web.Request) -> dict[str, Any]:
        if not request.can_read_body:
            return {}
        raw = await request.read()
        if not raw or not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise UIQueueError("bad_request", "Request body must be valid JSON") from exc
        if not isinstance(parsed, dict):
            raise UIQueueError("bad_request", "JSON body must be an object")
        return parsed

    # ------------------------------------------------------------------
    # WeChat Moments (`/v1/moments*` & `/v1/moment-notices*`)
    # ------------------------------------------------------------------

    def _require_sns(self) -> SnsManager:
        sns = getattr(self._watcher, "sns", None)
        if not isinstance(sns, SnsManager):
            raise SnsError("db_not_ready", "Moments database service is not initialized", status_code=503)
        return sns

    async def _handle_moments_list(self, request: web.Request) -> web.Response:
        sns = self._require_sns()
        author = (request.query.get("author") or "").strip() or None
        before = (request.query.get("before") or "").strip() or None
        pinned = (request.query.get("pinned") or "").strip().lower() in {"1", "true", "yes"}
        refresh_q = (request.query.get("refresh") or "").strip().lower()
        refresh = refresh_q in {"1", "true", "yes"}
        try:
            limit = max(1, min(50, int(request.query.get("limit") or 20)))
        except (TypeError, ValueError):
            return _error_response("invalid_moments_request", "Invalid limit parameter", 400)

        sns_db = await asyncio.to_thread(sns.find_sns_db)
        if refresh or (sns_db is None and refresh_q not in {"0", "false", "no"} and not before):
            refresh_fn = getattr(self._ui_queue, "refresh_moments", None)
            if callable(refresh_fn):
                with contextlib.suppress(Exception):
                    await refresh_fn(force=refresh)

        page = await asyncio.to_thread(sns.list_moments, author=author, before=before, pinned=pinned, limit=limit)
        return web.json_response({"ok": True, **page})

    async def _handle_moment_detail(self, request: web.Request) -> web.Response:
        sns = self._require_sns()
        moment_id = (request.match_info.get("moment_id") or "").strip()
        if not moment_id.isdigit():
            return _error_response("invalid_moments_request", f"Invalid moment_id: {moment_id!r}", 400)
        refresh = (request.query.get("refresh") or "").strip().lower() in {"1", "true", "yes"}
        if refresh:
            refresh_fn = getattr(self._ui_queue, "refresh_moments", None)
            if callable(refresh_fn):
                with contextlib.suppress(Exception):
                    await refresh_fn(force=True)
        post = await asyncio.to_thread(sns.get_moment, moment_id)
        if post is None:
            return _error_response("moment_not_found", f"Moment {moment_id!r} not found", 404)
        return web.json_response({"ok": True, "post": post})

    async def _handle_moments_status(self, _request: web.Request) -> web.Response:
        sns = self._require_sns()
        status = await asyncio.to_thread(sns.get_status)
        return web.json_response(status)

    async def _handle_moments_read(self, request: web.Request) -> web.Response:
        sns = self._require_sns()
        body: dict[str, Any] = {}
        if request.can_read_body:
            with contextlib.suppress(Exception):
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        raw_up_to = body.get("upTo")
        up_to: int | None = None
        if raw_up_to is not None:
            try:
                up_to = int(raw_up_to)
            except (TypeError, ValueError):
                return _error_response("invalid_moments_request", "Invalid upTo timestamp", 400)
        res = await asyncio.to_thread(sns.mark_feed_read, up_to=up_to)
        emit_fn = getattr(self._watcher, "emit_event", None)
        if callable(emit_fn):
            emit_fn("moment_feed.read", {"origin": "local", "upTo": res.get("upTo"), "cleared": True})
        return web.json_response(res)

    async def _handle_moments_cover(self, request: web.Request) -> web.Response:
        sns = self._require_sns()
        wxid = (request.query.get("wxid") or "").strip()
        got = await sns.fetch_cover(wxid)
        if got is None:
            return _error_response("own_cover_not_set", "Moments cover is not set or not cached locally", 404)
        raw, mime, rev = got
        return web.Response(
            body=raw,
            content_type=mime,
            headers={"X-Cover-Revision": rev, "Cache-Control": "private, max-age=600"},
        )

    async def _handle_moment_media(self, request: web.Request) -> web.StreamResponse:
        sns = self._require_sns()
        moment_id = (request.match_info.get("moment_id") or "").strip()
        idx_s = (request.match_info.get("index") or "").strip()
        if not moment_id.isdigit() or not idx_s.isdigit():
            return _error_response("invalid_moments_request", "Invalid moment_id or media index", 400)
        variant = (request.query.get("variant") or "full").strip().lower()
        if variant not in {"thumb", "full"}:
            return _error_response("invalid_moments_request", f"Invalid variant {variant!r}", 400)

        file_path, mime = await sns.resolve_moment_media_file(moment_id, int(idx_s), variant=variant)
        st = await asyncio.to_thread(file_path.stat)
        total_size = st.st_size
        etag = f'"{hashlib.sha256(f"{file_path.name}:{total_size}:{st.st_mtime_ns}".encode()).hexdigest()[:20]}"'

        inm = (request.headers.get("If-None-Match") or "").strip()
        range_header = (request.headers.get("Range") or "").strip()
        if inm and not range_header and (inm == etag or inm == "*"):
            return web.Response(
                status=304,
                headers={"ETag": etag, "Accept-Ranges": "bytes", "Cache-Control": "private, max-age=1800"},
            )

        if request.method == "HEAD":
            return web.Response(
                status=200,
                headers={
                    "Content-Type": mime,
                    "Content-Length": str(total_size),
                    "Accept-Ranges": "bytes",
                    "ETag": etag,
                },
            )

        if range_header:
            try:
                start, end = _parse_single_range(range_header, total_size)  # type: ignore[misc]
            except ValueError as exc:
                if "out of bounds" in str(exc) or "empty resource" in str(exc) or "Zero suffix" in str(exc):
                    return web.Response(
                        status=416,
                        headers={"Content-Range": f"bytes */{total_size}", "ETag": etag},
                    )
                return _error_response("bad_request", str(exc), 400)

            return await self._stream_chunks(
                request,
                _iter_file_range(file_path, start, end),
                status=206,
                mime=mime,
                content_length=end - start + 1,
                content_range=f"bytes {start}-{end}/{total_size}",
                extra_headers={"ETag": etag},
            )

        return await self._stream_chunks(
            request,
            _iter_file_range(file_path, 0, total_size - 1) if total_size > 0 else iter(()),
            status=200,
            mime=mime,
            content_length=total_size,
            extra_headers={"ETag": etag},
        )

    async def _handle_moments_upload(self, request: web.Request) -> web.Response:
        sns = self._require_sns()
        content_type = (request.content_type or "").lower()

        if content_type.startswith("multipart/"):
            async with self._stage_multipart(
                request,
                prefix="wxpyqup_",
                file_fields=lambda name: name == "file",
                default_filename="upload.bin",
            ) as staged:
                kind = staged.fields.get("kind", "image").strip().lower() or "image"
                explicit_filename = staged.fields.get("filename", "").strip()
                mime = staged.fields.get("mime", "").strip()
                if not staged.files or not staged.files[0].path.is_file():
                    return _error_response("bad_request", "multipart field 'file' is required", 400)
                sf = staged.files[0]
                if not mime:
                    mime = sf.content_type
                res = await asyncio.to_thread(
                    sns.stage_upload,
                    sf.path,
                    filename=explicit_filename or sf.path.name,
                    kind=kind,
                    mime=mime,
                )
                return web.json_response({"ok": True, **res})

        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be JSON or multipart/form-data", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)

        file_path_s = str(body.get("file_path") or "").strip()
        if not file_path_s:
            return _error_response("bad_request", "file_path is required", 400)
        src_path = _validate_json_file_path(file_path_s, token_file=self._token_file)
        if not await asyncio.to_thread(src_path.is_file):
            return _error_response("media_not_found", f"Upload file not found: {src_path.name}", 404)
        kind = str(body.get("kind") or "image").strip().lower()
        filename = _sanitize_filename(str(body.get("filename") or src_path.name))
        mime = str(body.get("mime") or "")
        staged_res = await asyncio.to_thread(sns.stage_upload, src_path, filename=filename, kind=kind, mime=mime)
        return web.json_response({"ok": True, **staged_res})

    async def _handle_moments_publish(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be valid JSON", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)

        content = body.get("content")
        if not isinstance(content, dict):
            return _error_response("invalid_moment_post", "content object is required", 400)
        visibility = body.get("visibility") if isinstance(body.get("visibility"), dict) else None
        raw_mentions = body.get("mentions")
        mentions: list[str] | None = None
        if isinstance(raw_mentions, list):
            mentions = [str(m).strip() for m in raw_mentions if str(m).strip()]

        result = await self._ui_queue.publish_moment(
            content,
            visibility=visibility,
            mentions=mentions,
        )
        return web.json_response(result)

    async def _handle_moment_like(self, request: web.Request) -> web.Response:
        moment_id = (request.match_info.get("moment_id") or "").strip()
        if not moment_id.isdigit():
            return _error_response("invalid_moments_request", f"Invalid moment_id: {moment_id!r}", 400)
        result = await self._ui_queue.like_moment(moment_id, unlike=False)
        return web.json_response(result)

    async def _handle_moment_unlike(self, request: web.Request) -> web.Response:
        moment_id = (request.match_info.get("moment_id") or "").strip()
        if not moment_id.isdigit():
            return _error_response("invalid_moments_request", f"Invalid moment_id: {moment_id!r}", 400)
        result = await self._ui_queue.like_moment(moment_id, unlike=True)
        return web.json_response(result)

    async def _handle_moment_comment(self, request: web.Request) -> web.Response:
        moment_id = (request.match_info.get("moment_id") or "").strip()
        if not moment_id.isdigit():
            return _error_response("invalid_moments_request", f"Invalid moment_id: {moment_id!r}", 400)
        try:
            body = await request.json()
        except Exception:
            return _error_response("bad_request", "Request body must be valid JSON", 400)
        if not isinstance(body, dict):
            return _error_response("bad_request", "JSON body must be an object", 400)
        text = str(body.get("text") or "")
        result = await self._ui_queue.comment_moment(moment_id, text)
        return web.json_response(result)

    async def _handle_moment_notices(self, request: web.Request) -> web.Response:
        sns = self._require_sns()
        unread = (request.query.get("unread") or "").strip().lower() in {"1", "true", "yes"}
        before = (request.query.get("before") or "").strip() or None
        try:
            limit = max(1, min(100, int(request.query.get("limit") or 20)))
        except (TypeError, ValueError):
            return _error_response("invalid_moments_request", "Invalid limit parameter", 400)
        page = await asyncio.to_thread(sns.list_notices, unread=unread, before=before, limit=limit)
        return web.json_response({"ok": True, **page})

    async def _handle_moment_notices_read(self, request: web.Request) -> web.Response:
        sns = self._require_sns()
        body: dict[str, Any] = {}
        if request.can_read_body:
            with contextlib.suppress(Exception):
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        raw_up_to = body.get("upTo")
        up_to: int | None = None
        if raw_up_to is not None:
            try:
                up_to = int(raw_up_to)
            except (TypeError, ValueError):
                return _error_response("invalid_moments_request", "Invalid upTo timestamp", 400)
        res = await asyncio.to_thread(sns.mark_notices_read, up_to=up_to)
        emit_fn = getattr(self._watcher, "emit_event", None)
        if callable(emit_fn):
            emit_fn(
                "moment_notice.read",
                {
                    "origin": "local",
                    "upTo": res.get("upTo"),
                    "updated": res.get("updated", 0),
                },
            )
        return web.json_response(res)

    def _sweep_orphan_staging_dirs(self) -> None:
        if not self.staging_dir.is_dir():
            return
        for pat in _ORPHAN_STAGING_PATTERNS:
            with contextlib.suppress(OSError):
                for entry in self.staging_dir.glob(pat):
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)

    async def start(self) -> None:
        """Bind and start serving on Unix Domain Socket (if configured) or TCP host:port."""
        self._shutdown_event.clear()
        await asyncio.to_thread(self._sweep_orphan_staging_dirs)
        self._runner = web.AppRunner(self.app, access_log=None, handler_cancellation=True)
        await self._runner.setup()

        if self.sock_path is not None:
            self.sock_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                if self.sock_path.exists():
                    self.sock_path.unlink()
            site = web.UnixSite(self._runner, str(self.sock_path))
            await site.start()
            with contextlib.suppress(OSError):
                os.chmod(self.sock_path, 0o660)
            chown_fn = getattr(os, "chown", None)
            if callable(chown_fn):
                with contextlib.suppress(OSError):
                    parent_gid = int(getattr(self.sock_path.parent.stat(), "st_gid", 0) or 0)
                    if parent_gid > 0:
                        chown_fn(self.sock_path, -1, parent_gid)
            self._site = site
            logger.info("wechatd listening on unix://%s", self.sock_path)
        else:
            bind_host = self.host or "127.0.0.1"
            bind_port = 0 if self.port is None else self.port
            site = web.TCPSite(self._runner, bind_host, bind_port)
            await site.start()
            self._site = site
            sockets = getattr(site, "_server", None)
            if sockets is not None and getattr(sockets, "sockets", None):
                self.bound_port = int(sockets.sockets[0].getsockname()[1])
            else:
                self.bound_port = bind_port
            logger.info("wechatd listening on http://%s:%s", bind_host, self.bound_port)

    async def stop(self) -> None:
        """Gracefully close active SSE streams, stop HTTP server, and clean up socket."""
        self._shutdown_event.set()
        hydrate_tasks = list(self._history_hydrate_inflight.values())
        for t in hydrate_tasks:
            t.cancel()
        if hydrate_tasks:
            await asyncio.gather(*hydrate_tasks, return_exceptions=True)
        self._history_hydrate_inflight.clear()
        staging_tasks = list(self._outbound_staging_tasks)
        for t in staging_tasks:
            t.cancel()
        if staging_tasks:
            await asyncio.gather(*staging_tasks, return_exceptions=True)
        self._outbound_staging_tasks.clear()
        for d in list(self._outbound_staging_dirs):
            await asyncio.to_thread(shutil.rmtree, d, True)
        self._outbound_staging_dirs.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
        if self.sock_path is not None:
            with contextlib.suppress(OSError):
                self.sock_path.unlink(missing_ok=True)


__all__ = ["WeChatdServer"]
