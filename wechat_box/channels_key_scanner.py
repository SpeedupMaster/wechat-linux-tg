"""Zero-injection read-only `/proc/<pid>/mem` recovery of WeChat Channels (`49/51`) `decode_key`.

Anti-Goal Invariant:
- Strictly read-only (`os.O_RDONLY`) access to `/proc/<pid>/smaps`, `/proc/<pid>/maps`,
  `/proc/<pid>/pagemap`, and `/proc/<pid>/mem`.
- NEVER calls `ptrace`, NEVER writes to target memory, NEVER uses MITM, Frida, GDB, or `LD_PRELOAD`.

Performance & Completeness Guarantees:
1. `/proc/<pid>/smaps` `Rss:` filtering skips uncommitted multi-gigabyte Chromium/V8/WASM virtual
   address reservations (`Rss: 0 kB`) in ~0 ms; for huge resident VMAs (`>= 64 MiB`), `/proc/<pid>/pagemap`
   present/swapped bits + 64 KiB C-level `memcmp` zero-block trimming avoid scanning empty zero pages.
2. Isolated candidate budgets prevent noisy `<finderFeed>` SQLite XML pages from starving tagged
   `decode_key` / `\"decode_key\"` literals or direct 131,072-byte WASM/JS `WxIsaac64` keystream recovery.
"""

from __future__ import annotations

import logging
import math
import os
import re
import struct
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from wechat_box.key_extractor import MemoryRegion, parse_proc_maps
from wechat_box.sns.isaac64 import (
    _U64_MASK,
    _VIDEO_ENCRYPT_PREFIX_BYTES,
    parse_isaac64_seed_u64,
    verify_decrypted_mp4_header,
    verify_isaac64_seed,
)

logger = logging.getLogger(__name__)

# Matches unescaped, single-escaped (`\"decode_key\":\"...\"` inside `resp_json`), and double-escaped JSON/XML/JS
_ASCII_TAGGED_KEY_RE = re.compile(
    rb"""(?:decode_key|decodeKey|videoDecodeKey|"seed"|'seed'|\\"seed\\")\s*[\\:=><"'\s]{1,24}(-?[1-9][0-9]{4,19})(?![0-9])"""
)
_ASCII_BARE_NUM_RE = re.compile(rb"(?<![0-9])-?[1-9][0-9]{4,19}(?![0-9])")

_UTF16LE_TAG_PATTERNS: tuple[bytes, ...] = tuple(
    s.encode("utf-16le")
    for s in ("decode_key", "decodeKey", "videoDecodeKey", '"seed"', '\\"seed\\"')
)
_UTF16LE_BARE_NUM_RE = re.compile(rb"(?:-\x00)?[1-9]\x00(?:[0-9]\x00){4,19}")

_RSS_LINE_RE = re.compile(r"^Rss:\s*(\d+)\s*kB", re.IGNORECASE)
_PAGE_SIZE = 4096
_ZERO_64K = b"\x00" * 65536
_ZERO_4M = b"\x00" * (4 * 1024 * 1024)
_HUGE_VMA_THRESHOLD = 64 * 1024 * 1024  # 64 MiB
_MAX_HUGE_VMA_FALLBACK_SCAN = 256 * 1024 * 1024  # 256 MiB when pagemap is unavailable
_MAX_SAFE_JS_INT_FLOAT = 9007199254740992.0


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
            tail = buf[pos : pos + 96]
            m = _UTF16LE_BARE_NUM_RE.search(tail)
            if m and m.start() <= 48:
                u = parse_isaac64_seed_u64(_decode_utf16le_digits(m.group(0)))
                if u is not None:
                    out.append(u)
    return out


def _iter_protobuf_varint_u64s(buf: bytes, *, limit: int = 24) -> list[int]:
    """Extract plausible 64-bit integer varints (`100_000 <= val < 2^64`) from wire-type 0 tags."""
    out: list[int] = []
    n = len(buf)
    idx = 0
    while idx < n and len(out) < limit:
        tag = buf[idx]
        idx += 1
        field_no = tag >> 3
        if (tag & 0x07) != 0 or not (1 <= field_no <= 64):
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


def _iter_binary_numeric_u64s(buf: bytes, *, limit: int = 32) -> list[int]:
    """Extract 4-byte-aligned V8 `HeapNumber` exact-integer doubles & 8-byte-aligned `uint64` seeds."""
    out: list[int] = []
    n = len(buf)
    # 1. V8 compressed-pointer HeapNumber: [4-byte compressed map][8-byte IEEE-754 double] (4-byte aligned!)
    for off in range(0, n - 7, 4):
        if len(out) >= limit:
            break
        dval = struct.unpack_from("<d", buf, off)[0]
        if math.isfinite(dval) and 100_000.0 <= dval <= _MAX_SAFE_JS_INT_FLOAT and dval == math.trunc(dval):
            out.append(int(dval))
    # 2. 8-byte aligned uint64 (C++ FinderMedia struct / V8 BigInt / WASM i64)
    for off in range(0, n - 7, 8):
        if len(out) >= limit:
            break
        uval = struct.unpack_from("<Q", buf, off)[0]
        if 100_000 <= uval <= _U64_MASK:
            out.append(uval)
    return out


def _parse_candidate_regions_with_smaps(pid_dir: Path) -> tuple[list[tuple[MemoryRegion, int | None]], int, int]:
    """Parse candidate regions from `/proc/<pid>/smaps` (skipping `Rss: 0 kB`), falling back to `maps`.

    Returns `(regions_with_rss_kb, total_rss_kb, skipped_zero_rss_count)`.
    """
    smaps_path = pid_dir / "smaps"
    try:
        smaps_text = smaps_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        smaps_text = ""

    if smaps_text:
        parsed: list[tuple[MemoryRegion, int | None]] = []
        cur_region: MemoryRegion | None = None
        cur_rss: int | None = None
        total_rss_kb = 0
        skipped_zero = 0

        def _commit_current() -> None:
            nonlocal total_rss_kb, skipped_zero
            if cur_region is None or not cur_region.is_candidate():
                return
            if cur_rss is not None and cur_rss <= 0:
                skipped_zero += 1
                return
            if cur_rss is not None:
                total_rss_kb += cur_rss
            parsed.append((cur_region, cur_rss))

        for line in smaps_text.splitlines():
            hdr_list = parse_proc_maps(line)
            if hdr_list:
                _commit_current()
                cur_region = hdr_list[0]
                cur_rss = None
                continue
            if cur_region is not None and cur_rss is None:
                m_rss = _RSS_LINE_RE.match(line)
                if m_rss:
                    cur_rss = int(m_rss.group(1), 10)
        _commit_current()
        if parsed or skipped_zero > 0:
            return parsed, total_rss_kb, skipped_zero

    maps_path = pid_dir / "maps"
    try:
        maps_text = maps_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], 0, 0
    fallback = [(r, None) for r in parse_proc_maps(maps_text) if r.is_candidate()]
    return fallback, 0, 0


def _trim_zero_64k_edges(chunk: bytes) -> tuple[bytes, int]:
    """Strip leading and trailing 64 KiB all-zero blocks in C `memcmp` speed; return `(slice, start_offset)`."""
    n = len(chunk)
    if n == len(_ZERO_4M) and chunk == _ZERO_4M:
        return b"", n
    start = 0
    while start + 65536 <= n and chunk[start : start + 65536] == _ZERO_64K:
        start += 65536
    if start >= n:
        if chunk[start:] == (b"\x00" * (n - start)):
            return b"", n
    end = n
    while end - 65536 >= start and chunk[end - 65536 : end] == _ZERO_64K:
        end -= 65536
    if start == end and start < n:
        return b"", n
    active = chunk[start:end]
    if not any(active):
        return b"", n
    return active, start


def _load_pagemap_present_chunks(
    pid_dir: Path,
    region: MemoryRegion,
    chunk_size: int,
    *,
    has_known_rss: bool,
) -> set[int] | None:
    """For huge VMAs (`>= 64 MiB`), return chunk start addresses that contain at least one present/swapped page.

    Returns `None` when `/proc/<pid>/pagemap` is unavailable or kernel-masked to all zeros despite `Rss > 0`.
    """
    pm_path = pid_dir / "pagemap"
    if not pm_path.is_file():
        return None
    first_page = region.start // _PAGE_SIZE
    num_pages = max(1, (region.end - region.start) // _PAGE_SIZE)
    pm_bytes_len = num_pages * 8
    if pm_bytes_len > 64 * 1024 * 1024:
        # > 32 GiB single VMA: cap pagemap read to first 32 GiB
        pm_bytes_len = 64 * 1024 * 1024
        num_pages = pm_bytes_len // 8

    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    pm_fd = -1
    try:
        pm_fd = os.open(str(pm_path), open_flags)
        os.lseek(pm_fd, first_page * 8, os.SEEK_SET)
        pm_buf = os.read(pm_fd, pm_bytes_len)
    except OSError:
        return None
    finally:
        if pm_fd >= 0:
            try:
                os.close(pm_fd)
            except OSError:
                pass

    if len(pm_buf) < 8:
        return None

    pages_per_chunk = max(1, chunk_size // _PAGE_SIZE)
    pm_chunk_stride = pages_per_chunk * 8
    zero_stride = b"\x00" * pm_chunk_stride
    active_addrs: set[int] = set()
    any_flag_seen = False

    for chunk_idx, pm_off in enumerate(range(0, len(pm_buf), pm_chunk_stride)):
        sl = pm_buf[pm_off : pm_off + pm_chunk_stride]
        if len(sl) == pm_chunk_stride and sl == zero_stride:
            continue
        # Bit 63 = page present in RAM, Bit 62 = page in swap
        if any(b & 0xC0 for b in sl[7::8]):
            any_flag_seen = True
            active_addrs.add(region.start + chunk_idx * pages_per_chunk * _PAGE_SIZE)

    if not any_flag_seen and has_known_rss:
        return None
    return active_addrs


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
        if "crashpad" in combined:
            continue

        if "wechatappex" in combined or "radiumwmpf" in combined or "qtwebengineprocess" in combined:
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
    object_nonce_id: str = "",
    file_size: int = 0,
    width: int = 0,
    height: int = 0,
    duration_sec: float = 0.0,
) -> tuple[list[bytes], set[int]]:
    """Build byte anchors (ASCII, UTF-16LE, `<Q` object_id, CDN path) and ignored metadata ints."""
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

    clean_nonce = (object_nonce_id or "").strip().split("_", 1)[0].strip()
    if len(clean_nonce) >= 10:
        _add_str_anchor(clean_nonce)
        nonce_u64 = parse_isaac64_seed_u64(clean_nonce)
        if nonce_u64 is not None:
            ignored.add(nonce_u64)

    # Catches fresh `GetFinderObject` media objects even when CDN `encfilekey` & transcode `m=` rotated
    _add_str_anchor("251/20302/stodownload")

    for num in (file_size, width, height, int(round(duration_sec))):
        if isinstance(num, int) and num > 0:
            ignored.add(num & _U64_MASK)

    return anchors, ignored


def _try_extract_direct_video_keystream(
    mem_fd: int,
    *,
    chunk_base_addr: int,
    active_slice: bytes,
    active_offset: int,
    enc_head: bytes,
) -> bytes | None:
    """Recover a live 131,072-byte ISAAC-64 keystream buffer (`Uint8Array` or pre-reversed WASM `WxIsaac64`)."""
    if len(enc_head) < 16:
        return None
    ks_head3 = enc_head[0:3]  # MP4 box_size[0:3] == \x00\x00\x00
    ks_ftyp4 = bytes(enc_head[4 + i] ^ b"ftyp"[i] for i in range(4))
    probe_len = min(len(enc_head), 256)

    # 1. Forward 131,072-byte keystream (`decryptor_array` in JS `decrypt-worker` after `.reverse()`)
    pos = 0
    while True:
        idx = active_slice.find(ks_ftyp4, pos)
        if idx == -1:
            break
        pos = idx + 1
        if idx >= 4 and active_slice[idx - 4 : idx - 1] == ks_head3:
            ks_addr = chunk_base_addr + active_offset + idx - 4
            try:
                os.lseek(mem_fd, ks_addr, os.SEEK_SET)
                cand_ks = os.read(mem_fd, _VIDEO_ENCRYPT_PREFIX_BYTES)
            except OSError:
                cand_ks = b""
            if len(cand_ks) >= probe_len:
                dec_probe = bytes(enc_head[i] ^ cand_ks[i] for i in range(probe_len))
                if verify_decrypted_mp4_header(dec_probe) and len(cand_ks) == _VIDEO_ENCRYPT_PREFIX_BYTES:
                    return cand_ks

    # 2. Pre-reversed 131,072-byte WASM linear-memory buffer (`WxIsaac64::generate` before JS `.reverse()`)
    rev_ftyp4 = ks_ftyp4[::-1]
    rev_head3 = ks_head3[::-1]
    pos = 0
    while True:
        idx = active_slice.find(rev_ftyp4, pos)
        if idx == -1:
            break
        pos = idx + 1
        if idx + 8 <= len(active_slice) and active_slice[idx + 5 : idx + 8] == rev_head3:
            ks_end_addr = chunk_base_addr + active_offset + idx + 8
            ks_start_addr = ks_end_addr - _VIDEO_ENCRYPT_PREFIX_BYTES
            if ks_start_addr < 0:
                continue
            try:
                os.lseek(mem_fd, ks_start_addr, os.SEEK_SET)
                raw_wasm_buf = os.read(mem_fd, _VIDEO_ENCRYPT_PREFIX_BYTES)
            except OSError:
                raw_wasm_buf = b""
            if len(raw_wasm_buf) == _VIDEO_ENCRYPT_PREFIX_BYTES:
                cand_ks = raw_wasm_buf[::-1]
                dec_probe = bytes(enc_head[i] ^ cand_ks[i] for i in range(probe_len))
                if verify_decrypted_mp4_header(dec_probe):
                    return cand_ks

    return None


def scan_proc_for_channels_key(
    enc_head: bytes,
    *,
    proc_root: Path = Path("/proc"),
    primary_wechat_pid: int | None = None,
    raw_url: str = "",
    md5: str = "",
    object_id: str = "",
    object_nonce_id: str = "",
    is_video: bool = True,
    file_size: int = 0,
    width: int = 0,
    height: int = 0,
    duration_sec: float = 0.0,
    chunk_size: int = 4 * 1024 * 1024,
    window_bytes: int = 1536,
    max_candidates: int = 1000,
    max_tagged_candidates: int = 1000,
    stats_out: dict[str, Any] | None = None,
) -> str | bytes | None:
    """Scan read-only `/proc/<pid>/mem` of `WeChatAppEx` and `wechat` for a verified `decode_key` or 128K keystream."""
    t0 = time.monotonic()
    if stats_out is not None:
        stats_out.clear()
    if len(enc_head) < 12:
        return None

    pids = discover_channels_pids(proc_root, primary_wechat_pid=primary_wechat_pid)
    if not pids:
        if stats_out is not None:
            stats_out.update({"pids": [], "elapsed_ms": 0})
        return None

    anchors, ignored_u64s = build_channels_memory_anchors(
        raw_url=raw_url,
        md5=md5,
        object_id=object_id,
        object_nonce_id=object_nonce_id,
        file_size=file_size,
        width=width,
        height=height,
        duration_sec=duration_sec,
    )
    tested: set[int] = set(ignored_u64s)
    tagged_evals = 0
    anchor_evals = 0
    bytes_read_total = 0
    regions_scanned = 0
    regions_skipped_zero_rss = 0
    total_rss_kb_seen = 0
    overlap = max(256, int(window_bytes))
    eff_chunk = max(65536, int(chunk_size))

    def _record_stats() -> None:
        if stats_out is not None:
            stats_out.update(
                {
                    "pids": pids,
                    "regions_scanned": regions_scanned,
                    "regions_skipped_zero_rss": regions_skipped_zero_rss,
                    "rss_mb": round(total_rss_kb_seen / 1024.0, 1),
                    "read_mb": round(bytes_read_total / (1024.0 * 1024.0), 1),
                    "tagged_evals": tagged_evals,
                    "anchor_evals": anchor_evals,
                    "elapsed_ms": int(round((time.monotonic() - t0) * 1000.0)),
                }
            )

    def _check_tagged_seed(cand_u64: int | None) -> str | None:
        nonlocal tagged_evals
        if cand_u64 is None or cand_u64 in tested or tagged_evals >= max_tagged_candidates:
            return None
        tested.add(cand_u64)
        tagged_evals += 1
        if verify_isaac64_seed(enc_head, cand_u64, is_video=is_video):
            return str(cand_u64)
        return None

    def _check_anchor_seed(cand_u64: int | None) -> str | None:
        nonlocal anchor_evals
        if cand_u64 is None or cand_u64 in tested or anchor_evals >= max_candidates:
            return None
        tested.add(cand_u64)
        anchor_evals += 1
        if verify_isaac64_seed(enc_head, cand_u64, is_video=is_video):
            return str(cand_u64)
        return None

    def _scan_anchor_window(win: bytes, anchor_offset_in_win: int) -> str | None:
        for m in _ASCII_TAGGED_KEY_RE.finditer(win):
            hit = _check_tagged_seed(parse_isaac64_seed_u64(m.group(1).decode("ascii", errors="ignore")))
            if hit is not None:
                return hit
        for u in _iter_utf16le_tagged_seeds(win):
            hit = _check_tagged_seed(u)
            if hit is not None:
                return hit

        if anchor_evals >= max_candidates:
            return None

        # Skip chat `<finderFeed>` SQLite/UI XML copies that lack any `decode` tag
        win_low = win.lower()
        if b"finderfeed>" in win_low and b"decode" not in win_low:
            return None

        # Order bare ASCII/UTF-16LE numbers by byte distance to the anchor and cap to 32 per window
        bare_candidates: list[tuple[int, int]] = []
        for m in _ASCII_BARE_NUM_RE.finditer(win):
            u = parse_isaac64_seed_u64(m.group(0).decode("ascii", errors="ignore"))
            if u is not None and u not in tested:
                bare_candidates.append((abs(m.start() - anchor_offset_in_win), u))
        for m in _UTF16LE_BARE_NUM_RE.finditer(win):
            u = parse_isaac64_seed_u64(_decode_utf16le_digits(m.group(0)))
            if u is not None and u not in tested:
                bare_candidates.append((abs(m.start() - anchor_offset_in_win), u))
        bare_candidates.sort(key=lambda pair: pair[0])
        for _dist, u in bare_candidates[:32]:
            hit = _check_anchor_seed(u)
            if hit is not None:
                return hit

        # Tight `±256` byte binary neighborhood for Protobuf varints, V8 HeapNumbers, and uint64 fields
        b0 = max(0, anchor_offset_in_win - 256)
        b1 = min(len(win), anchor_offset_in_win + 256)
        tight_bin = win[b0:b1]
        for u in _iter_protobuf_varint_u64s(tight_bin, limit=20):
            hit = _check_anchor_seed(u)
            if hit is not None:
                return hit
        for u in _iter_binary_numeric_u64s(tight_bin, limit=24):
            hit = _check_anchor_seed(u)
            if hit is not None:
                return hit
        return None

    root = Path(proc_root)
    for pid in pids:
        pid_dir = root / str(pid)
        regions_with_rss, pid_rss_kb, pid_skipped = _parse_candidate_regions_with_smaps(pid_dir)
        total_rss_kb_seen += pid_rss_kb
        regions_skipped_zero_rss += pid_skipped
        if not regions_with_rss:
            continue

        open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        mem_path = pid_dir / "mem"
        mem_fd = -1
        try:
            mem_fd = os.open(str(mem_path), open_flags)
            for region, rss_kb in regions_with_rss:
                regions_scanned += 1
                present_chunks: set[int] | None = None
                region_end = region.end
                if region.size >= _HUGE_VMA_THRESHOLD:
                    present_chunks = _load_pagemap_present_chunks(
                        pid_dir,
                        region,
                        eff_chunk,
                        has_known_rss=bool(rss_kb and rss_kb > 0),
                    )
                    if present_chunks is None:
                        region_end = min(region.end, region.start + _MAX_HUGE_VMA_FALLBACK_SCAN)

                addr = region.start
                while addr < region_end:
                    if present_chunks is not None:
                        aligned_chunk_addr = region.start + ((addr - region.start) // eff_chunk) * eff_chunk
                        if aligned_chunk_addr not in present_chunks:
                            next_aligned = aligned_chunk_addr + eff_chunk
                            addr = max(addr + 1, next_aligned)
                            continue

                    to_read = min(eff_chunk, region_end - addr)
                    try:
                        os.lseek(mem_fd, addr, os.SEEK_SET)
                        chunk = os.read(mem_fd, to_read)
                    except OSError:
                        break
                    if not chunk:
                        break
                    bytes_read_total += len(chunk)

                    active, active_off = _trim_zero_64k_edges(chunk)
                    if active:
                        # 1. Immediate high-precision tagged `decode_key` / `\"decode_key\"` / `seed` literals
                        if tagged_evals < max_tagged_candidates:
                            for m in _ASCII_TAGGED_KEY_RE.finditer(active):
                                found = _check_tagged_seed(
                                    parse_isaac64_seed_u64(m.group(1).decode("ascii", errors="ignore"))
                                )
                                if found is not None:
                                    _record_stats()
                                    logger.info(
                                        "Recovered Channels decode_key via tagged literal (pid=%d, stats=%s)",
                                        pid,
                                        stats_out,
                                    )
                                    return found
                            for u in _iter_utf16le_tagged_seeds(active):
                                found = _check_tagged_seed(u)
                                if found is not None:
                                    _record_stats()
                                    logger.info(
                                        "Recovered Channels decode_key via UTF-16LE tagged literal (pid=%d, stats=%s)",
                                        pid,
                                        stats_out,
                                    )
                                    return found

                        # 2. Anchor-proximity window scan (`md5`, `encfilekey`, `objectId`, `251/20302/stodownload`)
                        if anchor_evals < max_candidates:
                            for anchor in anchors:
                                pos = 0
                                while True:
                                    idx = active.find(anchor, pos)
                                    if idx == -1:
                                        break
                                    pos = idx + len(anchor)
                                    w0 = max(0, idx - window_bytes)
                                    w1 = min(len(active), idx + len(anchor) + window_bytes)
                                    found = _scan_anchor_window(active[w0:w1], idx - w0)
                                    if found is not None:
                                        _record_stats()
                                        logger.info(
                                            "Recovered Channels decode_key via anchor proximity (pid=%d, stats=%s)",
                                            pid,
                                            stats_out,
                                        )
                                        return found

                        # 3. Direct 131,072-byte ISAAC-64 keystream buffer (`Uint8Array` or WASM `WxIsaac64`)
                        if is_video:
                            raw_ks = _try_extract_direct_video_keystream(
                                mem_fd,
                                chunk_base_addr=addr,
                                active_slice=active,
                                active_offset=active_off,
                                enc_head=enc_head,
                            )
                            if raw_ks is not None:
                                _record_stats()
                                logger.info(
                                    "Recovered Channels 128 KiB ISAAC-64 keystream directly from memory (pid=%d, stats=%s)",
                                    pid,
                                    stats_out,
                                )
                                return raw_ks

                    if addr + len(chunk) >= region_end:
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

    _record_stats()
    return None
