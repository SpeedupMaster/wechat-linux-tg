"""Multi-connection Telethon MTProto parallel big-file uploader & downloader (512 KiB x 4~8)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import secrets
from pathlib import Path
from typing import Any

from telethon import errors
from telethon.network.mtprotosender import MTProtoSender
from telethon.tl import functions, types
from telethon.tl.alltlobjects import LAYER

from .mem import schedule_trim_memory

log = logging.getLogger(__name__)
_TRIM_AFTER_TRANSFER_BYTES = 2 * 1024 * 1024

LARGE_FILE_THRESHOLD = 10 * 1024 * 1024  # 10 MiB
PART_SIZE = 512 * 1024  # 512 KiB (Telegram MTProto maximum part size)
DEFAULT_WORKERS = 4
MAX_WORKERS = 8

_RETRYABLE_RPC_ERRORS: tuple[type[BaseException], ...] = tuple(
    exc_cls
    for exc_cls in (
        getattr(errors, "ServerError", None),
        getattr(errors, "RpcCallFailError", None),
        getattr(errors, "RpcMcgetFailError", None),
        getattr(errors, "InterdcCallErrorError", None),
        getattr(errors, "InterdcCallRichErrorError", None),
        getattr(errors, "TimedOutError", None),
    )
    if isinstance(exc_cls, type)
)

_FLOOD_ERRORS: tuple[type[BaseException], ...] = tuple(
    exc_cls
    for exc_cls in (
        getattr(errors, "FloodWaitError", None),
        getattr(errors, "FloodPremiumWaitError", None),
    )
    if isinstance(exc_cls, type)
)


class _CdnRedirectError(RuntimeError):
    """Raised when `upload.GetFileRequest` returns `FileCdnRedirect` and must fall back."""


def _supports_native_parallel_mtproto(client: Any) -> bool:
    """Return True for a real Telethon `TelegramClient` capable of opening parallel `MTProtoSender`s."""
    session = getattr(client, "session", None)
    return bool(
        session is not None
        and getattr(session, "dc_id", None) is not None
        and getattr(session, "auth_key", None) is not None
        and callable(getattr(client, "_get_dc", None))
        and getattr(client, "_connection", None) is not None
        and getattr(client, "_init_request", None) is not None
        and getattr(client, "_log", None) is not None
    )


def _supports_borrowed_parallel_mtproto(client: Any) -> bool:
    """Return True for lightweight mock clients exposing `_borrow_exported_sender` without real Telethon internals."""
    return bool(
        not hasattr(client, "_create_exported_sender")
        and hasattr(client, "_borrow_exported_sender")
        and hasattr(client, "_return_exported_sender")
        and hasattr(client, "session")
        and getattr(client.session, "dc_id", None) is not None
    )


def _supports_parallel_mtproto(client: Any) -> bool:
    return _supports_native_parallel_mtproto(client) or _supports_borrowed_parallel_mtproto(client)


def _build_init_layer_request(client: Any, query: Any) -> functions.InvokeWithLayerRequest:
    """Clone `client._init_request` with a new `query` without mutating the client's shared template."""
    base = client._init_request
    init_req = functions.InitConnectionRequest(
        api_id=base.api_id,
        device_model=base.device_model,
        system_version=base.system_version,
        app_version=base.app_version,
        system_lang_code=base.system_lang_code,
        lang_pack=base.lang_pack,
        lang_code=base.lang_code,
        query=query,
        proxy=getattr(base, "proxy", None),
        params=getattr(base, "params", None),
    )
    return functions.InvokeWithLayerRequest(LAYER, init_req)


async def _connect_native_sender(
    client: Any,
    dc: Any,
    *,
    auth_key: Any,
    export_for_dc_id: int | None = None,
) -> Any:
    """Open and initialize one dedicated `MTProtoSender` connection to `dc`."""
    sender = MTProtoSender(
        auth_key,
        loggers=client._log,
        retries=getattr(client, "_connection_retries", 5),
        delay=getattr(client, "_retry_delay", 1),
        auto_reconnect=False,
        connect_timeout=getattr(client, "_timeout", 10),
    )
    try:
        await sender.connect(
            client._connection(
                dc.ip_address,
                dc.port,
                dc.id,
                loggers=client._log,
                proxy=getattr(client, "_proxy", None),
                local_addr=getattr(client, "_local_addr", None),
            )
        )
        if export_for_dc_id is not None:
            auth = await client(functions.auth.ExportAuthorizationRequest(export_for_dc_id))
            init_query: Any = functions.auth.ImportAuthorizationRequest(id=auth.id, bytes=auth.bytes)
        else:
            init_query = functions.help.GetConfigRequest()
        await sender.send(_build_init_layer_request(client, init_query))
        return sender
    except BaseException:
        with contextlib.suppress(Exception):
            await sender.disconnect()
        raise


async def _open_native_sender_pool(client: Any, dc_id: int, worker_count: int) -> list[Any]:
    """Create up to `worker_count` parallel `MTProtoSender` connections on `dc_id`.

    - Same DC (`dc_id == client.session.dc_id`): reuses `client.session.auth_key` directly without
      calling `auth.ExportAuthorizationRequest` (which Telegram rejects with `400 DC_ID_INVALID`).
    - Foreign DC (`dc_id != client.session.dc_id`): exports authorization once on the first sender
      and reuses its authorized `auth_key` across the remaining sibling connections.
    """
    home_dc_id = int(client.session.dc_id)
    dc = await client._get_dc(dc_id)
    use_same_dc = dc_id == home_dc_id
    senders: list[Any] = []
    shared_auth_key: Any = client.session.auth_key if use_same_dc else None

    if not use_same_dc:
        try:
            first = await _connect_native_sender(client, dc, auth_key=None, export_for_dc_id=dc_id)
            senders.append(first)
            shared_auth_key = getattr(first, "auth_key", None)
        except errors.DcIdInvalidError:
            # Session's stored dc_id was stale and we are already connected to `dc_id`.
            shared_auth_key = client.session.auth_key

    remaining = worker_count - len(senders)
    if remaining > 0 and shared_auth_key is not None:
        results = await asyncio.gather(
            *(_connect_native_sender(client, dc, auth_key=shared_auth_key) for _ in range(remaining)),
            return_exceptions=True,
        )
        first_err: BaseException | None = None
        for res in results:
            if isinstance(res, BaseException):
                if isinstance(res, asyncio.CancelledError):
                    await _close_native_sender_pool(senders)
                    raise res
                if first_err is None:
                    first_err = res
            else:
                senders.append(res)
        if not senders and first_err is not None:
            raise first_err

    if not senders:
        raise RuntimeError(f"Failed to open parallel MTProto senders for DC {dc_id}")
    return senders


async def _close_native_sender_pool(senders: list[Any]) -> None:
    if not senders:
        return
    await asyncio.gather(*(s.disconnect() for s in senders), return_exceptions=True)


async def _send_part_with_retry(
    sender: Any,
    req: Any,
    *,
    flood_sleep_threshold: float = 60.0,
    max_attempts: int = 5,
) -> Any:
    """Send one MTProto file-part request with transient RPC & FloodWait retries."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return await sender.send(req)
        except _FLOOD_ERRORS as exc:
            wait_s = max(1, int(getattr(exc, "seconds", 1) or 1))
            if attempt >= max_attempts or wait_s > flood_sleep_threshold:
                raise
            log.debug("Parallel MTProto transfer FloodWait (%ds); retrying attempt %d/%d", wait_s, attempt, max_attempts)
            await asyncio.sleep(wait_s)
        except _RETRYABLE_RPC_ERRORS as exc:
            if attempt >= max_attempts:
                raise
            delay = min(4.0, 0.5 * attempt)
            log.debug(
                "Parallel MTProto part RPC error (%s); retrying attempt %d/%d in %.1fs",
                type(exc).__name__,
                attempt,
                max_attempts,
                delay,
            )
            await asyncio.sleep(delay)


def _normalize_download_part_size(part_size: int) -> int:
    """Pick the largest power-of-2 multiple of 4 KiB <= `part_size` (<= 512 KiB) so 1 MiB % limit == 0."""
    clamped = max(4096, min(PART_SIZE, int(part_size)))
    size = 4096
    while size * 2 <= clamped:
        size *= 2
    return size


def _resolve_download_location(
    media_or_location: Any,
    file_size: int = 0,
) -> tuple[Any, int, int | None]:
    """Extract `(InputFileLocation, resolved_size, dc_id)` from a Telethon `Message`, `Document`, or location."""
    if isinstance(
        media_or_location,
        (
            types.InputDocumentFileLocation,
            types.InputPhotoFileLocation,
            types.InputFileLocation,
        ),
    ):
        return (
            media_or_location,
            int(file_size or 0),
            getattr(media_or_location, "dc_id", None),
        )

    doc = None
    if isinstance(media_or_location, types.Document):
        doc = media_or_location
    else:
        doc = getattr(media_or_location, "document", None)
        if doc is None:
            media = getattr(media_or_location, "media", None)
            doc = getattr(media, "document", None)

    if doc is not None:
        doc_id = getattr(doc, "id", None)
        access_hash = getattr(doc, "access_hash", None)
        file_reference = getattr(doc, "file_reference", None)
        doc_size = int(getattr(doc, "size", 0) or 0)
        doc_dc = getattr(doc, "dc_id", None)
        if doc_id is not None and access_hash is not None and file_reference is not None:
            loc = types.InputDocumentFileLocation(
                id=int(doc_id),
                access_hash=int(access_hash),
                file_reference=bytes(file_reference),
                thumb_size="",
            )
            return loc, int(file_size or doc_size), (int(doc_dc) if doc_dc is not None else None)

    return media_or_location, int(file_size or 0), None


async def upload_file_fast(
    client: Any,
    file_data: bytes | Path,
    *,
    file_name: str = "",
    workers: int = DEFAULT_WORKERS,
    part_size: int = PART_SIZE,
    large_threshold: int = LARGE_FILE_THRESHOLD,
) -> Any:
    """Upload a file to Telegram, using parallel MTProto DC senders for large files (`> 10 MiB`).

    Falls back cleanly to `client.upload_file(...)` for small files, non-Telethon mock clients,
    or if parallel connection setup/upload fails.
    """
    if isinstance(file_data, Path):
        resolved_name = file_name or file_data.name
        size = (await asyncio.to_thread(file_data.stat)).st_size
        is_path = True
    else:
        resolved_name = file_name or "file.bin"
        size = len(file_data)
        is_path = False

    use_native = _supports_native_parallel_mtproto(client)
    use_borrowed = not use_native and _supports_borrowed_parallel_mtproto(client)

    if size <= large_threshold or (not use_native and not use_borrowed):
        return await client.upload_file(file_data, file_name=resolved_name)

    part_sz = max(4096, min(PART_SIZE, int(part_size)))
    # Align part size to 1024 bytes as required by MTProto
    part_sz = (part_sz // 1024) * 1024 or PART_SIZE
    total_parts = max(1, math.ceil(size / part_sz))
    if total_parts > 3000 and part_sz < PART_SIZE:
        part_sz = PART_SIZE
        total_parts = max(1, math.ceil(size / part_sz))

    worker_count = max(1, min(MAX_WORKERS, int(workers), total_parts))
    file_id = secrets.randbits(63)
    dc_id = int(client.session.dc_id)
    flood_threshold = float(getattr(client, "flood_sleep_threshold", 60.0) or 60.0)

    senders: list[Any] = []
    fallback_exc: Exception | None = None
    try:
        if use_native:
            senders = await _open_native_sender_pool(client, dc_id, worker_count)
        else:
            for _ in range(worker_count):
                sender = await client._borrow_exported_sender(dc_id)
                senders.append(sender)

        queue: asyncio.Queue[int | None] = asyncio.Queue()
        for part_idx in range(total_parts):
            queue.put_nowait(part_idx)
        for _ in range(len(senders)):
            queue.put_nowait(None)

        fh = await asyncio.to_thread(file_data.open, "rb") if is_path else None
        read_lock = asyncio.Lock()

        def _read_at_sync(offset: int, length: int) -> bytes:
            assert fh is not None
            fh.seek(offset)
            return fh.read(length)

        async def _read_chunk(idx: int) -> bytes:
            offset = idx * part_sz
            if fh is not None:
                async with read_lock:
                    return await asyncio.to_thread(_read_at_sync, offset, part_sz)
            assert isinstance(file_data, bytes)
            return file_data[offset : offset + part_sz]

        async def _worker(sender: Any) -> None:
            while True:
                idx = await queue.get()
                if idx is None:
                    return
                chunk = await _read_chunk(idx)
                req = functions.upload.SaveBigFilePartRequest(
                    file_id=file_id,
                    file_part=idx,
                    file_total_parts=total_parts,
                    bytes=chunk,
                )
                ok = await _send_part_with_retry(sender, req, flood_sleep_threshold=flood_threshold)
                if not ok:
                    raise RuntimeError(f"SaveBigFilePartRequest failed at part {idx}/{total_parts}")

        try:
            await asyncio.gather(*(_worker(s) for s in senders))
        finally:
            if fh is not None:
                await asyncio.to_thread(fh.close)

        if size >= _TRIM_AFTER_TRANSFER_BYTES:
            schedule_trim_memory(min_interval=30.0)
        return types.InputFileBig(id=file_id, parts=total_parts, name=resolved_name)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if not callable(getattr(client, "upload_file", None)):
            raise
        fallback_exc = exc
    finally:
        if use_native:
            await _close_native_sender_pool(senders)
        else:
            for sender in senders:
                try:
                    await client._return_exported_sender(sender)
                except Exception:
                    pass

    log.warning(
        "Parallel MTProto upload failed for %s (%d bytes, dc=%d): %s; falling back to client.upload_file",
        resolved_name,
        size,
        dc_id,
        fallback_exc,
    )
    return await client.upload_file(file_data, file_name=resolved_name)


async def _fallback_download_media(client: Any, media_or_location: Any, out_path: Path | None) -> bytes | Path:
    if out_path is not None:
        res = await client.download_media(media_or_location, file=str(out_path))
        return Path(res) if res else out_path
    data = await client.download_media(media_or_location, file=bytes)
    return data or b""


async def download_file_fast(
    client: Any,
    media_or_location: Any,
    *,
    file_size: int = 0,
    out_path: Path | None = None,
    workers: int = DEFAULT_WORKERS,
    part_size: int = PART_SIZE,
    large_threshold: int = LARGE_FILE_THRESHOLD,
) -> bytes | Path:
    """Download a file from Telegram, using parallel `upload.GetFileRequest` for large files.

    Automatically extracts `InputDocumentFileLocation` + `size` + `dc_id` from a Telethon
    `Message` or `Document` when `size > large_threshold`. When `out_path` is provided, writes
    each downloaded part directly to disk at `offset` instead of buffering the entire file in RAM.
    Falls back cleanly to `client.download_media(...)` on CDN redirects, DC migrations, or pool errors.
    """
    location, resolved_size, loc_dc_id = _resolve_download_location(media_or_location, file_size)
    is_input_location = isinstance(
        location,
        (
            types.InputDocumentFileLocation,
            types.InputPhotoFileLocation,
            types.InputFileLocation,
        ),
    )

    use_native = _supports_native_parallel_mtproto(client)
    use_borrowed = not use_native and _supports_borrowed_parallel_mtproto(client)

    if resolved_size <= large_threshold or not is_input_location or (not use_native and not use_borrowed):
        return await _fallback_download_media(client, media_or_location, out_path)

    part_sz = _normalize_download_part_size(part_size)
    total_parts = max(1, math.ceil(resolved_size / part_sz))
    worker_count = max(1, min(MAX_WORKERS, int(workers), total_parts))
    dc_id = int(loc_dc_id or client.session.dc_id)
    flood_threshold = float(getattr(client, "flood_sleep_threshold", 60.0) or 60.0)

    fh = None
    write_lock = asyncio.Lock()
    mem_buf: bytearray | None = None
    senders: list[Any] = []
    completed = False
    fallback_exc: Exception | None = None

    def _write_at_sync(offset: int, payload: bytes) -> None:
        assert fh is not None
        fh.seek(offset)
        fh.write(payload)

    try:
        if use_native:
            senders = await _open_native_sender_pool(client, dc_id, worker_count)
        else:
            for _ in range(worker_count):
                sender = await client._borrow_exported_sender(dc_id)
                senders.append(sender)

        if out_path is not None:
            await asyncio.to_thread(out_path.parent.mkdir, parents=True, exist_ok=True)
            fh = await asyncio.to_thread(out_path.open, "wb")
        else:
            mem_buf = bytearray(resolved_size)

        queue: asyncio.Queue[int | None] = asyncio.Queue()
        for idx in range(total_parts):
            queue.put_nowait(idx)
        for _ in range(len(senders)):
            queue.put_nowait(None)

        async def _worker(sender: Any) -> None:
            while True:
                idx = await queue.get()
                if idx is None:
                    return
                offset = idx * part_sz
                req = functions.upload.GetFileRequest(
                    location=location,
                    offset=offset,
                    limit=part_sz,
                )
                result = await _send_part_with_retry(sender, req, flood_sleep_threshold=flood_threshold)
                if isinstance(result, types.upload.FileCdnRedirect):
                    raise _CdnRedirectError(f"CDN redirect to DC {result.dc_id}")
                chunk = bytes(getattr(result, "bytes", b"") or b"")
                if not chunk:
                    continue
                remaining = resolved_size - offset
                if remaining <= 0:
                    continue
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]
                if fh is not None:
                    async with write_lock:
                        await asyncio.to_thread(_write_at_sync, offset, chunk)
                elif mem_buf is not None:
                    mem_buf[offset : offset + len(chunk)] = chunk

        await asyncio.gather(*(_worker(s) for s in senders))
        completed = True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if fh is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(fh.close)
            fh = None
        if out_path is not None:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(out_path.unlink, True)
        if not callable(getattr(client, "download_media", None)):
            raise
        fallback_exc = exc
    finally:
        if fh is not None:
            if completed:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(fh.truncate, resolved_size)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(fh.close)
        if use_native:
            await _close_native_sender_pool(senders)
        else:
            for sender in senders:
                try:
                    await client._return_exported_sender(sender)
                except Exception:
                    pass

    if fallback_exc is not None:
        log.warning(
            "Parallel MTProto download failed (size=%d, dc=%d): %s; falling back to client.download_media",
            resolved_size,
            dc_id,
            fallback_exc,
        )
        return await _fallback_download_media(client, media_or_location, out_path)

    if resolved_size >= _TRIM_AFTER_TRANSFER_BYTES:
        schedule_trim_memory(min_interval=30.0)
    if out_path is not None:
        return out_path
    assert mem_buf is not None
    return bytes(mem_buf)
