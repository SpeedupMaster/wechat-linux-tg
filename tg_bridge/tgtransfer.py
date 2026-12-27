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
        size = file_data.stat().st_size
        is_path = True
    else:
        resolved_name = file_name or "file.bin"
        size = len(file_data)
        is_path = False

    if size <= large_threshold or not _supports_parallel_mtproto(client):
        if is_path:
            return await client.upload_file(file_data, file_name=resolved_name)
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

        fh = file_data.open("rb") if is_path else None
        read_lock = asyncio.Lock()

        async def _read_chunk(idx: int) -> bytes:
            offset = idx * part_sz
            if fh is not None:
                async with read_lock:
                    fh.seek(offset)
                    return fh.read(part_sz)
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
                fh.close()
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

    Falls back cleanly to `client.download_media(...)` for small files or mock clients.
    """
    is_input_location = isinstance(
        media_or_location,
        (
            types.InputDocumentFileLocation,
            types.InputPhotoFileLocation,
            types.InputFileLocation,
        ),
    )

    if file_size <= large_threshold or not is_input_location or not _supports_parallel_mtproto(client):
        if out_path is not None:
            res = await client.download_media(media_or_location, file=str(out_path))
            return Path(res) if res else out_path
        data = await client.download_media(media_or_location, file=bytes)
        return data or b""

    part_sz = max(4096, min(PART_SIZE, int(part_size)))
    part_sz = (part_sz // 4096) * 4096 or PART_SIZE
    total_parts = max(1, math.ceil(file_size / part_sz))
    worker_count = max(1, min(MAX_WORKERS, int(workers), total_parts))
    dc_id = int(getattr(media_or_location, "dc_id", None) or client.session.dc_id)

    chunks: list[bytes] = [b""] * total_parts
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
                    location=media_or_location,
                    offset=offset,
                    limit=part_sz,
                )
                result = await sender.send(req)
                chunks[idx] = getattr(result, "bytes", b"")

        await asyncio.gather(*(_worker(s) for s in senders))
    finally:
        for sender in senders:
            try:
                await client._return_exported_sender(sender)
            except Exception:
                pass

    raw = b"".join(chunks)[:file_size]
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw)
        return out_path
    return raw
