"""Zero-injection read-only `/proc/<pid>/mem` recovery of WeChat Channels (`49/51`) `decode_key`.

Anti-Goal Invariant:
- Strictly read-only (`os.O_RDONLY`) access to `/proc/<pid>/maps` and `/proc/<pid>/mem`.
- NEVER calls `ptrace`, NEVER writes to target memory, NEVER uses MITM, Frida, GDB, or `LD_PRELOAD`.

Why this exists:
WeChat 4.x `49/51` `<finderFeed>` chat-share XML includes the CDN `<url>` (`251/20302/stodownload`,
whose first 128 KiB are ISAAC-64 encrypted with `X-encflag: 1`) but omits `<decodeKey>`.
When WeChat opens the Channels card (`wechat` `GetFinderObject` / `WeChatAppEx` `finderH5ExtTransfer`
or `decrypt-worker` `CUT` message), the 64-bit decimal `decode_key` / `seed` resides in process memory:
1. `WeChatAppEx` V8 heap (`SeqOneByteString` UTF-8/ASCII or `SeqTwoByteString` UTF-16LE when Chinese
   caption/nickname text forces 2-byte JS string representation, plus WASM `WxIsaac64` linear memory).
2. `wechat` main process heap (`FinderObject` / `FinderMedia` binary Protobuf & IPC JSON response).

Every candidate integer is cryptographically verified against the downloaded 32-byte encrypted media
header via `verify_isaac64_seed` (`ftyp` box magic + box size + ASCII major brand -> `< 2^-60` false
positive probability per candidate).
"""

from __future__ import annotations

import logging
import os
import re
import struct
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from wechat_box.key_extractor import parse_proc_maps
from wechat_box.sns.isaac64 import _U64_MASK, parse_isaac64_seed_u64, verify_isaac64_seed

logger = logging.getLogger(__name__)

_ASCII_TAGGED_KEY_RE = re.compile(
    rb"""(?:decode_key|decodeKey|videoDecodeKey|"seed"|'seed')\s*[:=><"'\s]{1,10}(-?[1-9][0-9]{4,19})(?![0-9])"""
)
_ASCII_BARE_NUM_RE = re.compile(rb"(?<![0-9])-?[1-9][0-9]{4,19}(?![0-9])")

_UTF16LE_TAG_PATTERNS: tuple[bytes, ...] = tuple(
    s.encode("utf-16le") for s in ("decode_key", "decodeKey", "videoDecodeKey", '"seed"')
)
_UTF16LE_BARE_NUM_RE = re.compile(rb"(?:-\x00)?[1-9]\x00(?:[0-9]\x00){4,19}")


def _decode_utf16le_digits(raw: bytes) -> str:
    return raw[::2].decode("ascii", errors="ignore")


def _iter_utf16le_tagged_seeds(buf: bytes) -> list[int]:
    out: list[int] = []
    for tag_b in _UTF16LE_TAG_PATTERNS:
        pos = 0
        while True:
            idx = buf.find(tag_b, pos)
            if idx == -1:
                break
            pos = idx + len(tag_b)
            tail = buf[pos : pos + 64]
            m = _UTF16LE_BARE_NUM_RE.search(tail)
            if m and m.start() <= 24:
                u = parse_isaac64_seed_u64(_decode_utf16le_digits(m.group(0)))
                if u is not None:
                    out.append(u)
    return out


def _iter_protobuf_varint_u64s(buf: bytes) -> list[int]:
    """Extract plausible 64-bit integer varints (`100_000 <= val < 2^64`) from wire-type 0 tags."""
    out: list[int] = []
    n = len(buf)
    idx = 0
    while idx < n:
        tag = buf[idx]
        idx += 1
        if (tag & 0x07) != 0 or (tag >> 3) == 0:
            continue
        val = 0
        shift = 0
        ok = False
        while idx < n and shift <= 63:
            b = buf[idx]
            idx += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                ok = True
                break
            shift += 7
        u64 = val & _U64_MASK
        if ok and 100_000 <= u64 <= _U64_MASK:
            out.append(u64)
    return out


def discover_channels_pids(
    proc_root: Path = Path("/proc"),
    *,
    primary_wechat_pid: int | None = None,
) -> list[int]:
    """Discover and prioritize PIDs holding Channels metadata (`WeChatAppEx` renderer -> browser -> `wechat`)."""
    root = Path(proc_root)
    if not root.is_dir():
        return [primary_wechat_pid] if primary_wechat_pid else []

    self_pid = os.getpid()
    prioritized: list[tuple[int, int]] = []
    seen_pids: set[int] = set()

    try:
        entries = list(root.iterdir())
    except OSError:
        return [primary_wechat_pid] if primary_wechat_pid else []

    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name, 10)
        if pid <= 0 or pid == self_pid:
            continue

        comm = ""
        cmdline_raw = b""
        try:
            comm_p = entry / "comm"
            if comm_p.is_file():
                comm = comm_p.read_text(encoding="utf-8", errors="ignore").strip().lower()
        except OSError:
            pass
        try:
            cmd_p = entry / "cmdline"
            if cmd_p.is_file():
                cmdline_raw = cmd_p.read_bytes()
        except OSError:
            pass

        cmd_text = cmdline_raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip().lower()
        combined = f"{comm} {cmd_text}"
        if "python" in combined or "wechat_box" in combined or "tg_bridge" in combined:
            continue

        if "wechatappex" in combined or "radiumwmpf" in combined:
            if "--type=gpu-process" in cmd_text or "--type=zygote" in cmd_text:
                continue
            prio = 0 if "--type=renderer" in cmd_text else 1
            prioritized.append((prio, pid))
            seen_pids.add(pid)
        elif (
            (primary_wechat_pid is not None and pid == primary_wechat_pid)
            or comm in {"wechat", "weixin"}
            or "/opt/wechat/wechat" in cmd_text
        ):
            prioritized.append((2, pid))
            seen_pids.add(pid)

    if primary_wechat_pid and primary_wechat_pid > 0 and primary_wechat_pid not in seen_pids:
        prioritized.append((2, int(primary_wechat_pid)))

    prioritized.sort(key=lambda item: (item[0], -item[1]))
    return [pid for _, pid in prioritized]


def build_channels_memory_anchors(
    *,
    raw_url: str = "",
    md5: str = "",
    object_id: str = "",
    file_size: int = 0,
    width: int = 0,
    height: int = 0,
    duration_sec: float = 0.0,
) -> tuple[list[bytes], set[int]]:
    """Build byte anchors (ASCII, UTF-16LE, `<Q` object_id) and ignored metadata ints for targeted scanning."""
    anchors: list[bytes] = []
    ignored: set[int] = {0, 131072}

    def _add_str_anchor(token: str) -> None:
        clean = token.strip()
        if len(clean) < 8:
            return
        for enc in (clean.encode("utf-8"), clean.encode("utf-16le")):
            if enc not in anchors:
                anchors.append(enc)

    clean_md5 = (md5 or "").strip().lower()
    if len(clean_md5) == 32:
        _add_str_anchor(clean_md5)

    if raw_url:
        parts = urlsplit(raw_url)
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            kl = k.lower()
            if kl in {"m", "md5"} and len(v.strip()) >= 16:
                _add_str_anchor(v.strip().lower())
            elif kl == "encfilekey" and len(v.strip()) >= 16:
                _add_str_anchor(v.strip()[:28])
            elif kl == "svrnonce" and v.strip().isdigit():
                ignored.add(int(v.strip(), 10) & _U64_MASK)

    clean_oid = (object_id or "").strip()
    if clean_oid:
        _add_str_anchor(clean_oid)
        oid_u64 = parse_isaac64_seed_u64(clean_oid)
        if oid_u64 is not None:
            ignored.add(oid_u64)
            oid_le = struct.pack("<Q", oid_u64)
            if oid_le not in anchors:
                anchors.append(oid_le)

    for num in (file_size, width, height, int(round(duration_sec))):
        if isinstance(num, int) and num > 0:
            ignored.add(num & _U64_MASK)

    return anchors, ignored


def scan_proc_for_channels_key(
    enc_head: bytes,
    *,
    proc_root: Path = Path("/proc"),
    primary_wechat_pid: int | None = None,
    raw_url: str = "",
    md5: str = "",
    object_id: str = "",
    is_video: bool = True,
    file_size: int = 0,
    width: int = 0,
    height: int = 0,
    duration_sec: float = 0.0,
    chunk_size: int = 4 * 1024 * 1024,
    window_bytes: int = 4096,
    max_candidates: int = 800,
) -> str | None:
    """Scan read-only `/proc/<pid>/mem` of `WeChatAppEx` and `wechat` for a verified ISAAC-64 `decode_key`."""
    if len(enc_head) < 12:
        return None

    pids = discover_channels_pids(proc_root, primary_wechat_pid=primary_wechat_pid)
    if not pids:
        return None

    anchors, ignored_u64s = build_channels_memory_anchors(
        raw_url=raw_url,
        md5=md5,
        object_id=object_id,
        file_size=file_size,
        width=width,
        height=height,
        duration_sec=duration_sec,
    )
    tested: set[int] = set(ignored_u64s)
    eval_count = 0
    overlap = max(256, int(window_bytes))
    eff_chunk = max(65536, int(chunk_size))

    def _check_seed(cand_u64: int | None) -> str | None:
        nonlocal eval_count
        if cand_u64 is None or cand_u64 in tested or eval_count >= max_candidates:
            return None
        tested.add(cand_u64)
        eval_count += 1
        if verify_isaac64_seed(enc_head, cand_u64, is_video=is_video):
            return str(cand_u64)
        return None

    def _scan_window(win: bytes, *, include_bare_and_varints: bool) -> str | None:
        for m in _ASCII_TAGGED_KEY_RE.finditer(win):
            hit = _check_seed(parse_isaac64_seed_u64(m.group(1).decode("ascii", errors="ignore")))
            if hit is not None:
                return hit
        for u in _iter_utf16le_tagged_seeds(win):
            hit = _check_seed(u)
            if hit is not None:
                return hit
        if not include_bare_and_varints:
            return None
        for m in _ASCII_BARE_NUM_RE.finditer(win):
            hit = _check_seed(parse_isaac64_seed_u64(m.group(0).decode("ascii", errors="ignore")))
            if hit is not None:
                return hit
        for m in _UTF16LE_BARE_NUM_RE.finditer(win):
            hit = _check_seed(parse_isaac64_seed_u64(_decode_utf16le_digits(m.group(0))))
            if hit is not None:
                return hit
        for u in _iter_protobuf_varint_u64s(win):
            hit = _check_seed(u)
            if hit is not None:
                return hit
        return None

    root = Path(proc_root)
    for pid in pids:
        if eval_count >= max_candidates:
            break
        maps_path = root / str(pid) / "maps"
        mem_path = root / str(pid) / "mem"
        try:
            maps_text = maps_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        regions = [r for r in parse_proc_maps(maps_text) if r.is_candidate()]
        if not regions:
            continue

        deferred_tagged: list[int] = []
        mem_fd = -1
        try:
            mem_fd = os.open(str(mem_path), os.O_RDONLY)
            for region in regions:
                if eval_count >= max_candidates:
                    break
                addr = region.start
                while addr < region.end and eval_count < max_candidates:
                    to_read = min(eff_chunk, region.end - addr)
                    try:
                        os.lseek(mem_fd, addr, os.SEEK_SET)
                        chunk = os.read(mem_fd, to_read)
                    except OSError:
                        break
                    if not chunk:
                        break

                    # 1. High-signal anchor-proximity windows for THIS video (`md5`, `encfilekey`, `objectId`)
                    for anchor in anchors:
                        pos = 0
                        while True:
                            idx = chunk.find(anchor, pos)
                            if idx == -1:
                                break
                            pos = idx + len(anchor)
                            w0 = max(0, idx - window_bytes)
                            w1 = min(len(chunk), idx + len(anchor) + window_bytes)
                            found = _scan_window(chunk[w0:w1], include_bare_and_varints=True)
                            if found is not None:
                                logger.info(
                                    "Recovered Channels ISAAC-64 decode_key via anchor proximity (pid=%d, evals=%d)",
                                    pid,
                                    eval_count,
                                )
                                return found

                    # 2. Collect explicit `decode_key` / `seed` tagged literals anywhere in the chunk
                    if len(deferred_tagged) < max_candidates:
                        for m in _ASCII_TAGGED_KEY_RE.finditer(chunk):
                            u = parse_isaac64_seed_u64(m.group(1).decode("ascii", errors="ignore"))
                            if u is not None and u not in tested:
                                deferred_tagged.append(u)
                        for u in _iter_utf16le_tagged_seeds(chunk):
                            if u not in tested:
                                deferred_tagged.append(u)

                    if addr + len(chunk) >= region.end:
                        break
                    step = max(1, len(chunk) - overlap)
                    addr += step
        except OSError:
            continue
        finally:
            if mem_fd >= 0:
                try:
                    os.close(mem_fd)
                except OSError:
                    pass

        for u in deferred_tagged:
            found = _check_seed(u)
            if found is not None:
                logger.info(
                    "Recovered Channels ISAAC-64 decode_key via tagged literal scan (pid=%d, evals=%d)",
                    pid,
                    eval_count,
                )
                return found

    return None
