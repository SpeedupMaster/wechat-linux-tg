"""Multi-connection Telethon MTProto parallel big-file uploader & downloader (512 KiB x 4~8)."""
from __future__ import annotations

import asyncio
import math
import secrets
from pathlib import Path
from typing import Any

from telethon.tl import functions, types

LARGE_FILE_THRESHOLD = 10 * 1024 * 1024  # 10 MiB
PART_SIZE = 512 * 1024  # 512 KiB (Telegram MTProto maximum part size)
DEFAULT_WORKERS = 4
MAX_WORKERS = 8


def _supports_parallel_mtproto(client: Any) -> bool:
    return bool(
        hasattr(client, "_borrow_exported_sender")
        and hasattr(client, "_return_exported_sender")
        and hasattr(client, "session")
        and getattr(client.session, "dc_id", None) is not None
    )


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

    Falls back cleanly to `client.upload_file(...)` for small files or non-Telethon mock clients.
    """
    if isinstance(file_data, Path):
        resolved_name = file_name or file_data.name
        size = (await asyncio.to_thread(file_data.stat)).st_size
        is_path = True
    else:
        resolved_name = file_name or "file.bin"
        size = len(file_data)
        is_path = False

    if size <= large_threshold or not _supports_parallel_mtproto(client):
        return await client.upload_file(file_data, file_name=resolved_name)

    part_sz = max(4096, min(PART_SIZE, int(part_size)))
    # Align part size to 1024 bytes as required by MTProto
    part_sz = (part_sz // 1024) * 1024 or PART_SIZE
    total_parts = max(1, math.ceil(size / part_sz))
    worker_count = max(1, min(MAX_WORKERS, int(workers), total_parts))
    file_id = secrets.randbits(63)
    dc_id = int(client.session.dc_id)

    senders: list[Any] = []
    try:
        for _ in range(worker_count):
            sender = await client._borrow_exported_sender(dc_id)
            senders.append(sender)

        queue: asyncio.Queue[int | None] = asyncio.Queue()
        for part_idx in range(total_parts):
            queue.put_nowait(part_idx)
        for _ in range(worker_count):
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
                ok = await sender.send(req)
                if not ok:
                    raise RuntimeError(f"SaveBigFilePartRequest failed at part {idx}/{total_parts}")

        try:
            await asyncio.gather(*(_worker(s) for s in senders))
        finally:
            if fh is not None:
                await asyncio.to_thread(fh.close)
    finally:
        for sender in senders:
            try:
                await client._return_exported_sender(sender)
            except Exception:
                pass

    return types.InputFileBig(id=file_id, parts=total_parts, name=resolved_name)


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

    if resolved_size <= large_threshold or not is_input_location or not _supports_parallel_mtproto(client):
        if out_path is not None:
            res = await client.download_media(media_or_location, file=str(out_path))
            return Path(res) if res else out_path
        data = await client.download_media(media_or_location, file=bytes)
        return data or b""

    part_sz = max(4096, min(PART_SIZE, int(part_size)))
    part_sz = (part_sz // 4096) * 4096 or PART_SIZE
    total_parts = max(1, math.ceil(resolved_size / part_sz))
    worker_count = max(1, min(MAX_WORKERS, int(workers), total_parts))
    dc_id = int(loc_dc_id or client.session.dc_id)

    fh = None
    write_lock = asyncio.Lock()
    mem_buf: bytearray | None = None

    if out_path is not None:
        await asyncio.to_thread(out_path.parent.mkdir, parents=True, exist_ok=True)
        fh = await asyncio.to_thread(out_path.open, "wb")
    else:
        mem_buf = bytearray(resolved_size)

    def _write_at_sync(offset: int, payload: bytes) -> None:
        assert fh is not None
        fh.seek(offset)
        fh.write(payload)

    senders: list[Any] = []
    try:
        for _ in range(worker_count):
            sender = await client._borrow_exported_sender(dc_id)
            senders.append(sender)

        queue: asyncio.Queue[int | None] = asyncio.Queue()
        for idx in range(total_parts):
            queue.put_nowait(idx)
        for _ in range(worker_count):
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
                result = await sender.send(req)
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
    finally:
        if fh is not None:
            try:
                await asyncio.to_thread(fh.truncate, resolved_size)
            except Exception:
                pass
            await asyncio.to_thread(fh.close)
        for sender in senders:
            try:
                await client._return_exported_sender(sender)
            except Exception:
                pass

    if out_path is not None:
        return out_path
    assert mem_buf is not None
    return bytes(mem_buf)
