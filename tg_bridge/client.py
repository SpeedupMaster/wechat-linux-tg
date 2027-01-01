"""Async HTTP + SSE client for `wechatd` over Unix Domain Socket or TCP."""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp
import httpx

_SAFE_FILENAME_RE = re.compile(r"[^\w\u4e00-\u9fff._ -]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


class WeChatdError(RuntimeError):
    """Base error returned by `wechatd`."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "wechatd_error",
        status_code: int = 500,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details or {}


class TargetMismatchError(WeChatdError):
    """Raised when `wechatd` refuses to send because the active chat header did not match."""


class AuthRequiredError(WeChatdError):
    """Raised on 401/403 token errors or when WeChat is offline."""


class NotFoundError(WeChatdError):
    """Raised on 404 responses."""


class VoiceUnavailableError(WeChatdError):
    """Raised when `wechatd` cannot send a native hold-to-talk voice bar (501)."""


def _sanitize_filename(name: str, fallback: str = "file.bin") -> str:
    raw_base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    no_ctrl = _CONTROL_CHARS_RE.sub("", raw_base)
    cleaned = _SAFE_FILENAME_RE.sub("_", no_ctrl).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:180]


def _read_token_file(token_file: Path | str | None) -> str:
    if not token_file:
        return ""
    p = Path(token_file)
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8").strip()


class WeChatdClient:
    """Async client talking to `wechatd` over UDS (`/run/wxbridge/wechatd.sock`) or TCP URL."""

    def __init__(
        self,
        *,
        uds_path: str | Path | None = None,
        base_url: str | None = None,
        token: str = "",
        token_file: str | Path | None = None,
        staging_dir: str | Path | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.uds_path = str(uds_path) if uds_path else ""
        self.base_url = (base_url or "http://wechatd").rstrip("/")
        self._explicit_token = token.strip()
        self.token_file = Path(token_file) if token_file else None
        self._token_cache: tuple[int, int, str] | None = None
        self.staging_dir = Path(staging_dir) if staging_dir else None
        self.timeout = float(timeout)

        if transport is None and self.uds_path and not base_url:
            transport = httpx.AsyncHTTPTransport(uds=self.uds_path)

        self._client = httpx.AsyncClient(
            transport=transport,
            base_url=self.base_url,
            timeout=httpx.Timeout(self.timeout, connect=10.0),
        )

    @property
    def token(self) -> str:
        if self._explicit_token:
            return self._explicit_token
        if not self.token_file:
            return ""
        try:
            st = self.token_file.stat()
        except OSError:
            self._token_cache = None
            return ""
        sig = (st.st_mtime_ns, st.st_size)
        if self._token_cache is not None and self._token_cache[0] == sig[0] and self._token_cache[1] == sig[1]:
            return self._token_cache[2]
        val = _read_token_file(self.token_file)
        self._token_cache = (sig[0], sig[1], val)
        return val

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        tok = self.token
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        if extra:
            headers.update(extra)
        return headers

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> WeChatdClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    @staticmethod
    def _raise_for_payload(resp: httpx.Response, payload: dict[str, Any] | None = None) -> None:
        status = resp.status_code
        data = payload
        if data is None:
            try:
                parsed = resp.json()
                data = parsed if isinstance(parsed, dict) else {}
            except Exception:
                data = {}
        ok = data.get("ok", status < 400)
        if status < 400 and ok is not False:
            return

        code = str(data.get("error") or data.get("code") or f"http_{status}")
        msg = str(data.get("message") or data.get("detail") or resp.text or f"HTTP {status}")
        lower_code = code.lower()

        if lower_code == "target_mismatch":
            raise TargetMismatchError(msg, code=code, status_code=status, details=data)
        if status == 501 or lower_code == "voice_unavailable":
            raise VoiceUnavailableError(msg, code=code, status_code=status, details=data)
        if status in (401, 403) or lower_code in ("unauthorized", "forbidden", "not_logged_in", "offline"):
            raise AuthRequiredError(msg, code=code, status_code=status, details=data)
        if status == 404 or lower_code == "not_found":
            raise NotFoundError(msg, code=code, status_code=status, details=data)
        raise WeChatdError(msg, code=code, status_code=status, details=data)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: Any = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        resp = await self._client.request(
            method,
            path,
            params=params,
            json=json_body,
            data=data,
            files=files,
            headers=self._auth_headers(),
            timeout=timeout or self.timeout,
        )
        try:
            parsed = resp.json()
            payload = parsed if isinstance(parsed, dict) else {"ok": resp.status_code < 400, "data": parsed}
        except Exception:
            payload = {}
        self._raise_for_payload(resp, payload)
        return payload

    # --- status & auth ----------------------------------------------------
    async def status(self) -> dict[str, Any]:
        return await self._request_json("GET", "/v1/status")

    async def auth_login(self, *, allow_qr: bool = True, force_qr: bool = False) -> dict[str, Any]:
        if allow_qr and not force_qr:
            json_body: dict[str, Any] | None = None
        else:
            json_body = {"allow_qr": allow_qr}
            if force_qr:
                json_body["force_qr"] = True
        return await self._request_json("POST", "/v1/auth/login", json_body=json_body, timeout=60.0)

    async def auth_screen(self) -> bytes:
        resp = await self._client.get("/v1/auth/screen", headers=self._auth_headers())
        if resp.status_code >= 400:
            self._raise_for_payload(resp)
        return resp.content

    # --- SSE event stream -------------------------------------------------
    async def iter_events(self, after: int = 0) -> AsyncIterator[dict[str, Any]]:
        """Stream SSE events from `GET /v1/events?after=<after>`."""
        headers = self._auth_headers({"Accept": "text/event-stream"})
        sse_timeout = httpx.Timeout(None, connect=15.0, read=75.0)
        async with self._client.stream(
            "GET",
            "/v1/events",
            params={"after": int(after)},
            headers=headers,
            timeout=sse_timeout,
        ) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                self._raise_for_payload(resp)

            ev_id: int | None = None
            ev_type: str = ""
            data_lines: list[str] = []

            async for raw_line in resp.aiter_lines():
                line = raw_line.rstrip("\r")
                if line == "":
                    if data_lines:
                        raw_data = "\n".join(data_lines)
                        data_lines.clear()
                        try:
                            parsed = json.loads(raw_data)
                        except ValueError:
                            parsed = {"data": raw_data}
                        if isinstance(parsed, dict):
                            if ev_id is not None and "id" not in parsed:
                                parsed["id"] = ev_id
                            if ev_type and "type" not in parsed:
                                parsed["type"] = ev_type
                            yield parsed
                    ev_id = None
                    ev_type = ""
                    continue

                if line.startswith(":"):
                    continue
                if line.startswith("id:"):
                    raw_id = line[3:].strip()
                    try:
                        ev_id = int(raw_id)
                    except ValueError:
                        ev_id = None
                elif line.startswith("event:"):
                    ev_type = line[6:].strip()
                elif line.startswith("data:"):
                    val = line[5:]
                    if val.startswith(" "):
                        val = val[1:]
                    data_lines.append(val)

            # Flush trailing event if stream ended without final blank line
            if data_lines:
                raw_data = "\n".join(data_lines)
                try:
                    parsed = json.loads(raw_data)
                except ValueError:
                    parsed = {"data": raw_data}
                if isinstance(parsed, dict):
                    if ev_id is not None and "id" not in parsed:
                        parsed["id"] = ev_id
                    if ev_type and "type" not in parsed:
                        parsed["type"] = ev_type
                    yield parsed

    # --- contacts & avatars -----------------------------------------------
    async def contacts(self) -> list[dict[str, Any]]:
        res = await self._request_json("GET", "/v1/contacts")
        items = res.get("contacts")
        return list(items) if isinstance(items, list) else []

    async def contact_labels(self) -> list[dict[str, Any]]:
        res = await self._request_json("GET", "/v1/contact-labels")
        items = res.get("labels")
        return list(items) if isinstance(items, list) else []

    async def friend_requests(self, *, limit: int = 100) -> list[dict[str, Any]]:
        res = await self._request_json("GET", "/v1/friends/requests", params={"limit": int(limit)})
        items = res.get("requests")
        return list(items) if isinstance(items, list) else []

    async def group_members(self, room_id: str) -> dict[str, Any]:
        encoded = quote(room_id, safe="")
        return await self._request_json("GET", f"/v1/groups/{encoded}/members")

    async def avatar(self, wx_id: str) -> bytes | None:
        encoded = quote(wx_id, safe="")
        resp = await self._client.get(f"/v1/avatars/{encoded}", headers=self._auth_headers())
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            self._raise_for_payload(resp)
        return resp.content

    async def get_message_item(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any] | None:
        """Read a single parsed WCDB message row via `GET /v1/messages/item` (returns `None` on 404)."""
        params: dict[str, str] = {"thread_id": thread_id}
        if msg_uid:
            params["msg_uid"] = msg_uid
        if svr_id:
            params["svr_id"] = svr_id
        resp = await self._client.get(
            "/v1/messages/item",
            params=params,
            headers=self._auth_headers(),
            timeout=15.0,
        )
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            self._raise_for_payload(resp)
        payload = resp.json()
        item = payload.get("item") if isinstance(payload, dict) else None
        return dict(item) if isinstance(item, dict) else None

    # --- media download ---------------------------------------------------
    async def download_media(
        self,
        msg_uid: str,
        *,
        tier: str = "full",
        byte_range: tuple[int, int] | None = None,
    ) -> tuple[bytes, str]:
        encoded = quote(msg_uid, safe="")
        extra: dict[str, str] = {}
        if byte_range is not None:
            start, end = int(byte_range[0]), int(byte_range[1])
            extra["Range"] = f"bytes={start}-{end}"
        resp = await self._client.get(
            f"/v1/media/{encoded}",
            params={"tier": tier},
            headers=self._auth_headers(extra),
            timeout=120.0,
        )
        if resp.status_code >= 400:
            self._raise_for_payload(resp)
        content_type = resp.headers.get("content-type", "application/octet-stream").split(";", 1)[0].strip()
        return resp.content, content_type

    async def channels_media(
        self,
        msg_uid: str,
        index: int = 0,
        *,
        tier: str = "full",
    ) -> tuple[bytes, str]:
        """Download an ISAAC-64 decrypted `49/51` Video Channels media item via `GET /v1/channels/{msg_uid}/media/{index}`."""
        encoded = quote(str(msg_uid).strip(), safe="")
        resp = await self._client.get(
            f"/v1/channels/{encoded}/media/{int(index)}",
            params={"tier": tier},
            headers=self._auth_headers(),
            timeout=120.0,
        )
        if resp.status_code >= 400:
            self._raise_for_payload(resp)
        mime = resp.headers.get("content-type", "application/octet-stream").split(";", 1)[0].strip()
        return resp.content, mime

    async def fetch_media(
        self,
        msg_uid: str,
        *,
        thread_id: str = "",
        svr_id: str = "",
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Trigger on-demand WeChat download for an unlanded media item via `POST /v1/media/{msg_uid}/fetch`."""
        encoded = quote(str(msg_uid).strip(), safe="")
        body: dict[str, Any] = {
            "thread_id": thread_id,
            "svr_id": svr_id,
            "timeout": float(timeout),
        }
        http_timeout = max(45.0, float(timeout) + 15.0)
        return await self._request_json("POST", f"/v1/media/{encoded}/fetch", json_body=body, timeout=http_timeout)

    async def iter_media(
        self,
        msg_uid: str,
        *,
        tier: str = "full",
        chunk_size: int = 65536,
    ) -> AsyncIterator[bytes]:
        encoded = quote(msg_uid, safe="")
        async with self._client.stream(
            "GET",
            f"/v1/media/{encoded}",
            params={"tier": tier},
            headers=self._auth_headers(),
            timeout=httpx.Timeout(120.0, connect=10.0),
        ) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                self._raise_for_payload(resp)
            async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                if chunk:
                    yield chunk

    async def download_media_to_file(
        self,
        msg_uid: str,
        dest_path: Path,
        *,
        tier: str = "full",
        chunk_size: int = 65536,
    ) -> tuple[Path, str]:
        """Stream media directly to `dest_path` without buffering the whole payload in RAM."""
        encoded = quote(msg_uid, safe="")
        await asyncio.to_thread(dest_path.parent.mkdir, parents=True, exist_ok=True)
        async with self._client.stream(
            "GET",
            f"/v1/media/{encoded}",
            params={"tier": tier},
            headers=self._auth_headers(),
            timeout=httpx.Timeout(120.0, connect=10.0),
        ) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                self._raise_for_payload(resp)
            content_type = resp.headers.get("content-type", "application/octet-stream").split(";", 1)[0].strip()
            fh = await asyncio.to_thread(dest_path.open, "wb")
            try:
                async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                    if chunk:
                        await asyncio.to_thread(fh.write, chunk)
            finally:
                await asyncio.to_thread(fh.close)
            return dest_path, content_type

    async def history_item_media(
        self,
        msg_uid: str,
        item_id: str,
        *,
        tier: str = "full",
    ) -> tuple[bytes, str]:
        enc_uid = quote(str(msg_uid).strip(), safe="")
        enc_iid = quote(str(item_id).strip(), safe="")
        resp = await self._client.get(
            f"/v1/history/{enc_uid}/items/{enc_iid}/media",
            params={"tier": tier},
            headers=self._auth_headers(),
            timeout=90.0,
        )
        if resp.status_code >= 400:
            self._raise_for_payload(resp)
        mime = resp.headers.get("content-type", "application/octet-stream").split(";", 1)[0].strip()
        return resp.content, mime

    def open_history_item_media_stream(
        self,
        msg_uid: str,
        item_id: str,
        *,
        tier: str = "full",
        range_header: str | None = None,
        if_range: str | None = None,
        if_none_match: str | None = None,
        method: str = "GET",
    ) -> Any:
        """Open a raw `httpx.Response` stream context manager for HTTP Range/HEAD history sub-media proxying."""
        enc_uid = quote(str(msg_uid).strip(), safe="")
        enc_iid = quote(str(item_id).strip(), safe="")
        extra: dict[str, str] = {}
        if range_header:
            extra["Range"] = range_header
        if if_range:
            extra["If-Range"] = if_range
        if if_none_match:
            extra["If-None-Match"] = if_none_match
        return self._client.stream(
            method.upper(),
            f"/v1/history/{enc_uid}/items/{enc_iid}/media",
            params={"tier": tier},
            headers=self._auth_headers(extra),
            timeout=httpx.Timeout(120.0, connect=10.0),
        )

    # --- sending ----------------------------------------------------------
    async def send_text(
        self,
        thread_id: str,
        text: str,
        *,
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
        reply_msg_uid: str = "",
        reply_svr_id: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "thread_id": thread_id,
            "text": text,
            "quote_prefix": quote_prefix,
            "mentions": mentions or [],
        }
        if reply_msg_uid:
            body["reply_msg_uid"] = reply_msg_uid
        if reply_svr_id:
            body["reply_svr_id"] = reply_svr_id
        return await self._request_json("POST", "/v1/send/text", json_body=body, timeout=60.0)

    def _can_use_staging(self) -> bool:
        if self.staging_dir is None:
            return False
        try:
            self.staging_dir.mkdir(parents=True, exist_ok=True)
            return self.staging_dir.is_dir() and os.access(self.staging_dir, os.W_OK)
        except OSError:
            return False

    @staticmethod
    def _write_staged_entries_sync(
        staging_dir: Path,
        entries: list[tuple[bytes | Path, str]],
        *,
        prefix: str = "",
        nested_slots: bool = False,
    ) -> tuple[Path, list[Path]]:
        subdir_name = f"{prefix}{secrets.token_hex(8)}"
        stage_subdir = staging_dir / subdir_name
        stage_subdir.mkdir(parents=True, exist_ok=True)
        staged_paths: list[Path] = []
        try:
            for idx, (data, safe_name) in enumerate(entries):
                if nested_slots:
                    slot_dir = stage_subdir / f"{idx:02d}"
                    slot_dir.mkdir(parents=True, exist_ok=True)
                    target = slot_dir / safe_name
                else:
                    target = stage_subdir / safe_name
                if isinstance(data, Path):
                    shutil.copyfile(data, target)
                else:
                    target.write_bytes(bytes(data))
                staged_paths.append(target)
            return stage_subdir, staged_paths
        except BaseException:
            shutil.rmtree(stage_subdir, ignore_errors=True)
            raise

    @asynccontextmanager
    async def _staged_files(
        self,
        entries: list[tuple[bytes | Path, str]],
        *,
        prefix: str = "",
        nested_slots: bool = False,
    ) -> AsyncIterator[list[Path] | None]:
        """Stage one or more files into `staging_dir` on a worker thread and clean up afterwards."""
        can_stage = await asyncio.to_thread(self._can_use_staging)
        if not can_stage or self.staging_dir is None:
            yield None
            return
        stage_subdir, staged_paths = await asyncio.to_thread(
            self._write_staged_entries_sync,
            self.staging_dir,
            entries,
            prefix=prefix,
            nested_slots=nested_slots,
        )
        try:
            yield staged_paths
        finally:
            await asyncio.to_thread(shutil.rmtree, stage_subdir, True)

    async def send_media(
        self,
        thread_id: str,
        kind: str,
        data: bytes | Path,
        *,
        filename: str = "",
        caption: str = "",
    ) -> dict[str, Any]:
        """Send media via shared staging_dir JSON or fallback multipart/form-data."""
        if isinstance(data, Path):
            inferred_name = filename or data.name
        else:
            inferred_name = filename or f"{kind}.bin"
        safe_name = _sanitize_filename(inferred_name, fallback=f"{kind}.bin")

        async with self._staged_files([(data, safe_name)]) as staged:
            if staged is not None:
                body = {
                    "thread_id": thread_id,
                    "kind": kind,
                    "file_path": str(staged[0]),
                    "filename": safe_name,
                    "caption": caption,
                }
                return await self._request_json("POST", "/v1/send/media", json_body=body, timeout=120.0)

        # Fallback: multipart/form-data when staging_dir is unavailable
        raw = await asyncio.to_thread(data.read_bytes) if isinstance(data, Path) else data
        return await self._request_json(
            "POST",
            "/v1/send/media",
            data={
                "thread_id": thread_id,
                "kind": kind,
                "filename": inferred_name,
                "caption": caption,
            },
            files={"file": (safe_name, raw, "application/octet-stream")},
            timeout=120.0,
        )

    async def send_media_batch(
        self,
        thread_id: str,
        items: list[dict[str, Any]],
        *,
        caption: str = "",
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Send an ordered batch of media items (`[{data, filename, kind}, ...]`) via `POST /v1/send/media_batch`."""
        if not items:
            raise ValueError("send_media_batch requires at least one media item")

        prepared: list[tuple[bytes | Path, str, str]] = []
        for idx, item in enumerate(items):
            kind = str(item.get("kind") or "file").strip() or "file"
            data = item["data"]
            raw_name = str(item.get("filename") or "").strip()
            inferred = raw_name or (data.name if isinstance(data, Path) else f"{kind}_{idx + 1}.bin")
            safe_name = _sanitize_filename(inferred, fallback=f"{kind}_{idx + 1}.bin")
            prepared.append((data, safe_name, kind))

        async with self._staged_files(
            [(d, name) for d, name, _k in prepared],
            prefix="batch_",
            nested_slots=True,
        ) as staged:
            if staged is not None:
                file_entries = [
                    {"file_path": str(path), "filename": safe_name, "kind": kind}
                    for path, (_d, safe_name, kind) in zip(staged, prepared, strict=False)
                ]
                body: dict[str, Any] = {
                    "thread_id": thread_id,
                    "files": file_entries,
                    "caption": caption,
                    "quote_prefix": quote_prefix,
                    "mentions": mentions or [],
                }
                return await self._request_json("POST", "/v1/send/media_batch", json_body=body, timeout=180.0)

        meta_files: list[dict[str, str]] = []
        mp_files: list[tuple[str, tuple[str, bytes, str]]] = []
        for idx, (data, safe_name, kind) in enumerate(prepared):
            raw_bytes = await asyncio.to_thread(data.read_bytes) if isinstance(data, Path) else bytes(data)
            meta_files.append({"filename": safe_name, "kind": kind})
            mp_files.append((f"file_{idx}", (safe_name, raw_bytes, "application/octet-stream")))

        meta_json = json.dumps(
            {
                "thread_id": thread_id,
                "files": meta_files,
                "caption": caption,
                "quote_prefix": quote_prefix,
                "mentions": mentions or [],
            },
            ensure_ascii=False,
        )
        return await self._request_json(
            "POST",
            "/v1/send/media_batch",
            data={"meta": meta_json},
            files=mp_files,
            timeout=180.0,
        )

    async def send_voice(
        self,
        thread_id: str,
        data: bytes | Path,
        *,
        filename: str = "voice.wav",
        hold_mode: str = "",
    ) -> dict[str, Any]:
        """Send a PCM WAV segment as a native WeChat hold-to-talk voice bar via `POST /v1/send/voice`."""
        inferred_name = filename or (data.name if isinstance(data, Path) else "voice.wav")
        safe_name = _sanitize_filename(inferred_name, fallback="voice.wav")

        async with self._staged_files([(data, safe_name)]) as staged:
            if staged is not None:
                body: dict[str, Any] = {
                    "thread_id": thread_id,
                    "file_path": str(staged[0]),
                }
                if hold_mode:
                    body["hold_mode"] = hold_mode
                return await self._request_json("POST", "/v1/send/voice", json_body=body, timeout=120.0)

        raw = await asyncio.to_thread(data.read_bytes) if isinstance(data, Path) else data
        form_data: dict[str, Any] = {"thread_id": thread_id}
        if hold_mode:
            form_data["hold_mode"] = hold_mode
        return await self._request_json(
            "POST",
            "/v1/send/voice",
            data=form_data,
            files={"file": (safe_name, raw, "audio/wav")},
            timeout=120.0,
        )

    async def claim_payment(
        self,
        thread_id: str,
        kind: str,
        *,
        svr_id: str = "",
        hint_texts: list[str] | None = None,
    ) -> dict[str, Any]:
        """Trigger manual 1v1 red-packet opening or transfer receipt confirmation via `POST /v1/pay/claim`."""
        body: dict[str, Any] = {
            "thread_id": thread_id,
            "kind": kind,
            "svr_id": svr_id,
            "hint_texts": hint_texts or [],
        }
        return await self._request_json("POST", "/v1/pay/claim", json_body=body, timeout=45.0)

    async def revoke_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any]:
        """Revoke a self-sent WeChat message via `POST /v1/revoke`."""
        body: dict[str, Any] = {
            "thread_id": thread_id,
            "msg_uid": msg_uid,
            "svr_id": svr_id,
        }
        return await self._request_json("POST", "/v1/revoke", json_body=body, timeout=45.0)

    async def forward_native(
        self,
        src_thread_id: str,
        dest_thread_id: str,
        messages: list[dict[str, str]],
        *,
        mode: str = "combine",
    ) -> dict[str, Any]:
        """Trigger native WeChat UI forward (`Forward...` or `Select...` -> `Combine and Forward`) via `POST /v1/forward/native`."""
        body: dict[str, Any] = {
            "src_thread_id": src_thread_id,
            "dest_thread_id": dest_thread_id,
            "mode": mode,
            "messages": messages,
        }
        return await self._request_json("POST", "/v1/forward/native", json_body=body, timeout=90.0)

    async def accept_friend(
        self,
        *,
        request_id: str = "",
        wxid: str = "",
        nickname: str = "",
        greeting: str = "",
        remark: str = "",
    ) -> dict[str, Any]:
        """Accept a pending WeChat friend verification request via `POST /v1/friends/accept`."""
        body: dict[str, Any] = {
            "request_id": request_id,
            "wxid": wxid,
            "nickname": nickname,
            "greeting": greeting,
            "remark": remark,
        }
        return await self._request_json("POST", "/v1/friends/accept", json_body=body, timeout=45.0)

    async def pat_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any]:
        """Trigger WeChat native '拍一拍' via `POST /v1/pat`."""
        body: dict[str, Any] = {
            "thread_id": thread_id,
            "msg_uid": msg_uid,
            "svr_id": svr_id,
        }
        return await self._request_json("POST", "/v1/pat", json_body=body, timeout=45.0)

    async def replace_text(
        self,
        thread_id: str,
        text: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        quote_prefix: str = "",
        reply_msg_uid: str = "",
        reply_svr_id: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Atomically recall an eligible self-sent WeChat text message and send `text` via `POST /v1/replace_text`."""
        body: dict[str, Any] = {
            "thread_id": thread_id,
            "msg_uid": msg_uid,
            "svr_id": svr_id,
            "text": text,
            "quote_prefix": quote_prefix,
            "mentions": mentions or [],
        }
        if reply_msg_uid:
            body["reply_msg_uid"] = reply_msg_uid
        if reply_svr_id:
            body["reply_svr_id"] = reply_svr_id
        return await self._request_json("POST", "/v1/replace_text", json_body=body, timeout=60.0)

    async def calls_current(self) -> dict[str, Any]:
        """Fetch current 1-on-1 VoIP call state and virtual device capabilities via `GET /v1/calls/current`."""
        return await self._request_json("GET", "/v1/calls/current", timeout=15.0)

    async def dial_call(self, thread_id: str, *, media: str = "voice") -> dict[str, Any]:
        """Initiate an outbound 1-on-1 direct WeChat call via `POST /v1/calls/dial`."""
        body: dict[str, Any] = {
            "thread_id": thread_id,
            "media": "video" if (media or "").strip().lower() == "video" else "voice",
        }
        return await self._request_json("POST", "/v1/calls/dial", json_body=body, timeout=30.0)

    async def answer_call(self, call_id: str = "") -> dict[str, Any]:
        """Answer an incoming 1-on-1 WeChat call via `POST /v1/calls/answer`."""
        body: dict[str, Any] = {"call_id": call_id} if call_id else {}
        return await self._request_json("POST", "/v1/calls/answer", json_body=body, timeout=20.0)

    async def reject_call(self, call_id: str = "") -> dict[str, Any]:
        """Reject an incoming 1-on-1 WeChat call via `POST /v1/calls/reject`."""
        body: dict[str, Any] = {"call_id": call_id} if call_id else {}
        return await self._request_json("POST", "/v1/calls/reject", json_body=body, timeout=20.0)

    async def hangup_call(self, call_id: str = "") -> dict[str, Any]:
        """Hang up an active or dialing 1-on-1 WeChat call via `POST /v1/calls/hangup`."""
        body: dict[str, Any] = {"call_id": call_id} if call_id else {}
        return await self._request_json("POST", "/v1/calls/hangup", json_body=body, timeout=20.0)

    async def mute_call(self, muted: bool, *, call_id: str = "") -> dict[str, Any]:
        """Toggle uplink microphone mute via `POST /v1/calls/mute`."""
        body: dict[str, Any] = {"muted": bool(muted)}
        if call_id:
            body["call_id"] = call_id
        return await self._request_json("POST", "/v1/calls/mute", json_body=body, timeout=15.0)

    async def set_call_camera(self, enabled: bool, *, call_id: str = "") -> dict[str, Any]:
        """Toggle uplink camera streaming via `POST /v1/calls/camera`."""
        body: dict[str, Any] = {"enabled": bool(enabled)}
        if call_id:
            body["call_id"] = call_id
        return await self._request_json("POST", "/v1/calls/camera", json_body=body, timeout=15.0)

    async def switch_call_to_voice(self, call_id: str = "") -> dict[str, Any]:
        """Downgrade an active video call to voice-only via `POST /v1/calls/switch_voice`."""
        body: dict[str, Any] = {"call_id": call_id} if call_id else {}
        return await self._request_json("POST", "/v1/calls/switch_voice", json_body=body, timeout=20.0)

    @asynccontextmanager
    async def connect_call_media(self, call_id: str) -> AsyncIterator[aiohttp.ClientWebSocketResponse]:
        """Open a full-duplex binary media WebSocket `/v1/calls/{call_id}/media` over UDS or TCP."""
        safe_id = quote((call_id or "").strip(), safe="")
        connector: aiohttp.BaseConnector | None = None
        if self.uds_path and (not self.base_url or self.base_url == "http://wechatd"):
            connector = aiohttp.UnixConnector(path=self.uds_path)
            ws_url = f"http://localhost/v1/calls/{safe_id}/media"
        else:
            ws_base = self.base_url
            if ws_base.startswith("https://"):
                ws_base = "wss://" + ws_base[8:]
            elif ws_base.startswith("http://"):
                ws_base = "ws://" + ws_base[7:]
            ws_url = f"{ws_base}/v1/calls/{safe_id}/media"

        async with aiohttp.ClientSession(connector=connector, headers=self._auth_headers()) as session:
            async with session.ws_connect(ws_url, max_msg_size=4 * 1024 * 1024, heartbeat=15.0) as ws:
                yield ws

    # --- Moments (朋友圈) -------------------------------------------------
    async def moments(
        self,
        *,
        author: str | None = None,
        before: str | None = None,
        pinned: bool = False,
        limit: int = 20,
        refresh: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if author:
            params["author"] = author
        if before:
            params["before"] = before
        if pinned:
            params["pinned"] = "1"
        if refresh:
            params["refresh"] = "1"
        return await self._request_json("GET", "/v1/moments", params=params, timeout=45.0)

    async def moment(self, moment_id: str, *, refresh: bool = False) -> dict[str, Any]:
        encoded = quote(str(moment_id).strip(), safe="")
        params: dict[str, Any] = {"refresh": "1"} if refresh else {}
        res = await self._request_json("GET", f"/v1/moments/{encoded}", params=params, timeout=45.0)
        post = res.get("post")
        return dict(post) if isinstance(post, dict) else res

    async def moments_status(self) -> dict[str, Any]:
        return await self._request_json("GET", "/v1/moments/status")

    async def mark_moments_read(self, *, up_to: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"upTo": int(up_to)} if up_to is not None else {}
        return await self._request_json("POST", "/v1/moments/read", json_body=body)

    async def moment_notices(
        self,
        *,
        unread: bool = False,
        before: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if unread:
            params["unread"] = "1"
        if before:
            params["before"] = before
        return await self._request_json("GET", "/v1/moment-notices", params=params)

    async def mark_moment_notices_read(self, *, up_to: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"upTo": int(up_to)} if up_to is not None else {}
        return await self._request_json("POST", "/v1/moment-notices/read", json_body=body)

    async def moments_cover(self, *, wxid: str = "") -> tuple[bytes, str, str] | None:
        params: dict[str, Any] = {"wxid": wxid} if wxid else {}
        resp = await self._client.get("/v1/moments/cover", params=params, headers=self._auth_headers())
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            self._raise_for_payload(resp)
        mime = resp.headers.get("content-type", "image/jpeg").split(";", 1)[0].strip()
        rev = (resp.headers.get("x-cover-revision") or "").strip()
        return resp.content, mime, rev

    async def moment_media(
        self,
        moment_id: str,
        index: int,
        *,
        variant: str = "full",
    ) -> tuple[bytes, str]:
        encoded = quote(str(moment_id).strip(), safe="")
        resp = await self._client.get(
            f"/v1/moments/{encoded}/media/{int(index)}",
            params={"variant": variant},
            headers=self._auth_headers(),
            timeout=90.0,
        )
        if resp.status_code >= 400:
            self._raise_for_payload(resp)
        mime = resp.headers.get("content-type", "application/octet-stream").split(";", 1)[0].strip()
        return resp.content, mime

    def open_moment_media_stream(
        self,
        moment_id: str,
        index: int,
        *,
        variant: str = "full",
        range_header: str | None = None,
        if_range: str | None = None,
        if_none_match: str | None = None,
        method: str = "GET",
    ) -> Any:
        """Open a raw `httpx.Response` stream context manager for HTTP Range/HEAD media proxying."""
        encoded = quote(str(moment_id).strip(), safe="")
        extra: dict[str, str] = {}
        if range_header:
            extra["Range"] = range_header
        if if_range:
            extra["If-Range"] = if_range
        if if_none_match:
            extra["If-None-Match"] = if_none_match
        return self._client.stream(
            method.upper(),
            f"/v1/moments/{encoded}/media/{int(index)}",
            params={"variant": variant},
            headers=self._auth_headers(extra),
            timeout=httpx.Timeout(120.0, connect=10.0),
        )

    async def upload_moment_media(
        self,
        data: bytes | Path,
        *,
        filename: str = "",
        kind: str = "image",
        mime: str = "",
    ) -> dict[str, Any]:
        inferred = filename or (data.name if isinstance(data, Path) else ("video.mp4" if kind == "video" else "photo.jpg"))
        safe_name = _sanitize_filename(inferred, fallback="video.mp4" if kind == "video" else "photo.jpg")

        async with self._staged_files([(data, safe_name)]) as staged:
            if staged is not None:
                return await self._request_json(
                    "POST",
                    "/v1/moments/uploads",
                    json_body={
                        "file_path": str(staged[0]),
                        "filename": safe_name,
                        "kind": kind,
                        "mime": mime,
                    },
                    timeout=90.0,
                )

        raw = await asyncio.to_thread(data.read_bytes) if isinstance(data, Path) else data
        return await self._request_json(
            "POST",
            "/v1/moments/uploads",
            data={"kind": kind, "filename": safe_name, "mime": mime},
            files={"file": (safe_name, raw, mime or "application/octet-stream")},
            timeout=90.0,
        )

    async def post_moment(
        self,
        content: dict[str, Any],
        *,
        visibility: dict[str, Any] | None = None,
        mentions: list[str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"content": content}
        if visibility is not None:
            body["visibility"] = visibility
        if mentions:
            body["mentions"] = mentions
        return await self._request_json("POST", "/v1/moments", json_body=body, timeout=120.0)

