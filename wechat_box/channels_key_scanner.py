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
from collections.abc import Callable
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

# Matches unescaped, single-escaped (`\"decode_key\":\"...\"` inside `resp_json`), double-escaped, and URL-encoded JSON/XML/JS
_ASCII_TAGGED_KEY_RE = re.compile(
    rb"""(?:decode_key|decodeKey|videoDecodeKey|decrypt_key|decryptKey|enc_key|encKey|"seed"|'seed'|\\"seed\\")(?:%[0-9a-fA-F]{2}|\s|[\\:=><"']){1,28}(-?[1-9][0-9]{4,19})(?![0-9])"""
)
_ASCII_TAG_GROUPS: tuple[tuple[bytes, tuple[bytes, ...]], ...] = (
    (b"decode", (b"decode_key", b"decodeKey")),
    (b"DecodeKey", (b"videoDecodeKey",)),
    (b"decrypt", (b"decrypt_key", b"decryptKey")),
    (b"enc_key", (b"enc_key",)),
    (b"encKey", (b"encKey",)),
    (b"seed", (b'"seed"', b"'seed'", b'\\"seed\\"')),
)
_ASCII_BARE_NUM_RE = re.compile(rb"(?<![0-9])-?[1-9][0-9]{4,19}(?![0-9])")

_UTF16LE_TAG_GROUPS: tuple[tuple[bytes, tuple[bytes, ...]], ...] = (
    ("decode".encode("utf-16le"), ("decode_key".encode("utf-16le"), "decodeKey".encode("utf-16le"))),
    ("DecodeKey".encode("utf-16le"), ("videoDecodeKey".encode("utf-16le"),)),
    ("decrypt".encode("utf-16le"), ("decrypt_key".encode("utf-16le"), "decryptKey".encode("utf-16le"))),
    ("enc_key".encode("utf-16le"), ("enc_key".encode("utf-16le"),)),
    ("encKey".encode("utf-16le"), ("encKey".encode("utf-16le"),)),
    ("seed".encode("utf-16le"), ('"seed"'.encode("utf-16le"), '\\"seed\\"'.encode("utf-16le"))),
)
_UTF16LE_TAG_PATTERNS: tuple[bytes, ...] = tuple(
    pat for _coarse, pats in _UTF16LE_TAG_GROUPS for pat in pats
)
_ZERO_8K = b"\x00" * 8192
_UTF16LE_BARE_NUM_RE = re.compile(rb"(?:-\x00)?[1-9]\x00(?:[0-9]\x00){4,19}")
_ASCII_PRINTABLE_RUN_RE = re.compile(rb"[\x20-\x7e]{20,}")
_UTF16LE_PRINTABLE_RUN_RE = re.compile(rb"(?:[\x20-\x7e]\x00){16,}")

_UTF16LE_XML_NOISE_TAGS: tuple[bytes, ...] = tuple(
    s.encode("utf-16le") for s in ("finderfeed>", "<medialist>", "</medialist>", "</media>")
)
_UTF16LE_KEY_HINTS: tuple[bytes, ...] = tuple(s.encode("utf-16le") for s in ("decode", "seed", "enckey"))

_RSS_LINE_RE = re.compile(r"^Rss:\s*(\d+)\s*kB", re.IGNORECASE)
_PAGE_SIZE = 4096
_ZERO_64K = b"\x00" * 65536
_ZERO_4M = b"\x00" * (4 * 1024 * 1024)
_PAGEMAP_MIN_VMA_BYTES = 256 * 1024  # 256 KiB
_PAGEMAP_BLOCK_BYTES = 65536  # 64 KiB (16 pages = 128 pagemap bytes)
_HUGE_VMA_THRESHOLD = 64 * 1024 * 1024  # 64 MiB
_MAX_HUGE_VMA_FALLBACK_SCAN = 256 * 1024 * 1024  # 256 MiB when pagemap is unavailable
_MAX_SAFE_JS_INT_FLOAT = 9007199254740992.0


def _is_channels_candidate_region(region: MemoryRegion) -> bool:
    """Return True for anonymous heap/stack/V8/WASM VMAs and Chromium Mojo `/memfd:` or `/dev/shm/` buffers.

    Excludes file-backed `.so` shared libraries, binaries, fonts, SQLite `.db-shm` WAL files, and `/dev/dri*` MMIO.
    """
    if not region.readable or region.size <= 0:
        return False
    path = region.pathname.strip()
    if path in ("", "[heap]", "[stack]") or path.startswith("[anon"):
        return True
    if path.startswith(("/memfd:", "memfd:", "/dev/shm/")):
        return True
    return False


def _decode_utf16le_digits(raw: bytes) -> str:
    return raw[::2].decode("ascii", errors="ignore")


def _iter_ascii_tagged_seeds(buf: bytes) -> list[int]:
    """Fast C-level `bytes.find` prefilter for `_ASCII_TAGGED_KEY_RE` across multi-MiB binary chunks."""
    out: list[int] = []
    n = len(buf)
    for coarse, needles in _ASCII_TAG_GROUPS:
        if buf.find(coarse) == -1:
            continue
        for needle in needles:
            pos = 0
            nlen = len(needle)
            while True:
                idx = buf.find(needle, pos)
                if idx == -1:
                    break
                pos = idx + nlen
                m = _ASCII_TAGGED_KEY_RE.match(buf, idx, min(n, idx + nlen + 128))
                if m is not None:
                    u = parse_isaac64_seed_u64(m.group(1).decode("ascii", errors="ignore"))
                    if u is not None:
                        out.append(u)
    return out


def _iter_utf16le_tagged_seeds(buf: bytes) -> list[int]:
    out: list[int] = []
    for coarse, tag_patterns in _UTF16LE_TAG_GROUPS:
        if buf.find(coarse) == -1:
            continue
        for tag_b in tag_patterns:
            pos = 0
            tlen = len(tag_b)
            while True:
                idx = buf.find(tag_b, pos)
                if idx == -1:
                    break
                pos = idx + tlen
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
    """Parse candidate regions from `/proc/<pid>/smaps` (skipping `Rss: 0 kB` and `.so` files), falling back to `maps`.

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
            if cur_region is None or not _is_channels_candidate_region(cur_region):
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
    fallback = [(r, None) for r in parse_proc_maps(maps_text) if _is_channels_candidate_region(r)]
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
    if start == 0 and end == n and n >= 65536:
        return chunk, 0
    active = chunk[start:end]
    if not active or active == (b"\x00" * len(active)):
        return b"", n
    return active, start


def _resolve_region_scan_spans(
    pid_dir: Path,
    region: MemoryRegion,
    *,
    rss_kb: int | None,
) -> list[tuple[int, int]]:
    """Return merged resident `(span_start, span_end)` intervals for `region` using 64 KiB `/proc/<pid>/pagemap` blocks.

    Consults `pagemap` for any sparse VMA `>= 256 KiB` (`region.size > rss_kb * 2048` or unknown `rss_kb`),
    eliminating gigabytes of uncommitted thread-stack, PartitionAlloc, and V8/WASM cage reads.
    """
    if region.size < _PAGEMAP_MIN_VMA_BYTES or (rss_kb is not None and rss_kb > 0 and region.size <= rss_kb * 2048):
        return [(region.start, region.end)]

    def _fallback_spans() -> list[tuple[int, int]]:
        cap_end = (
            min(region.end, region.start + _MAX_HUGE_VMA_FALLBACK_SCAN)
            if region.size >= _HUGE_VMA_THRESHOLD
            else region.end
        )
        return [(region.start, cap_end)] if cap_end > region.start else []

    pm_path = pid_dir / "pagemap"
    if not pm_path.is_file():
        return _fallback_spans()

    first_page = region.start // _PAGE_SIZE
    num_pages = max(1, (region.end - region.start) // _PAGE_SIZE)
    pm_bytes_len = num_pages * 8
    if pm_bytes_len > 64 * 1024 * 1024:
        # > 32 GiB single VMA: cap pagemap read to first 32 GiB
        pm_bytes_len = 64 * 1024 * 1024

    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    pm_fd = -1
    try:
        pm_fd = os.open(str(pm_path), open_flags)
        os.lseek(pm_fd, first_page * 8, os.SEEK_SET)
        pm_buf = os.read(pm_fd, pm_bytes_len)
    except OSError:
        return _fallback_spans()
    finally:
        if pm_fd >= 0:
            try:
                os.close(pm_fd)
            except OSError:
                pass

    if len(pm_buf) < 8:
        return _fallback_spans()

    pages_per_block = max(1, _PAGEMAP_BLOCK_BYTES // _PAGE_SIZE)
    pm_block_stride = pages_per_block * 8
    zero_block = b"\x00" * pm_block_stride
    coarse_stride = len(_ZERO_8K)  # 8192 pagemap bytes = 1024 pages = 4 MiB VA
    spans: list[tuple[int, int]] = []
    any_flag_seen = False

    pm_len = len(pm_buf)
    for coarse_off in range(0, pm_len, coarse_stride):
        coarse_end = min(pm_len, coarse_off + coarse_stride)
        if (coarse_end - coarse_off) == coarse_stride and pm_buf[coarse_off:coarse_end] == _ZERO_8K:
            continue
        for pm_off in range(coarse_off, coarse_end, pm_block_stride):
            sl = pm_buf[pm_off : min(coarse_end, pm_off + pm_block_stride)]
            if len(sl) == pm_block_stride and sl == zero_block:
                continue
            # Bit 63 = page present in RAM, Bit 62 = page in swap
            if any(b & 0xC0 for b in sl[7::8]):
                any_flag_seen = True
                block_idx = pm_off // pm_block_stride
                b_start = region.start + block_idx * _PAGEMAP_BLOCK_BYTES
                b_end = min(region.end, b_start + _PAGEMAP_BLOCK_BYTES)
                if spans and b_start <= spans[-1][1]:
                    spans[-1] = (spans[-1][0], max(spans[-1][1], b_end))
                elif b_end > b_start:
                    spans.append((b_start, b_end))

    if not any_flag_seen and bool(rss_kb and rss_kb > 0):
        return _fallback_spans()
    return spans


def discover_channels_pids(
    proc_root: Path = Path("/proc"),
    *,
    primary_wechat_pid: int | None = None,
    include_primary_wechat: bool = True,
) -> list[int]:
    """Discover and prioritize PIDs holding Channels metadata (`WeChatAppEx` renderer/utility -> browser -> `wechat`)."""
    root = Path(proc_root)
    if not root.is_dir():
        return [primary_wechat_pid] if (include_primary_wechat and primary_wechat_pid) else []

    self_pid = os.getpid()
    try:
        entries = list(root.iterdir())
    except OSError:
        return [primary_wechat_pid] if (include_primary_wechat and primary_wechat_pid) else []

    proc_records: list[tuple[int, str, str, int]] = []
    children_of: dict[int, list[int]] = {}
    inferred_primary = primary_wechat_pid if (primary_wechat_pid and primary_wechat_pid > 0) else None

    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name, 10)
        if pid <= 0 or pid == self_pid:
            continue

        comm = ""
        cmdline_raw = b""
        ppid = 0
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
        try:
            stat_p = entry / "stat"
            if stat_p.is_file():
                stat_tail = stat_p.read_text(encoding="utf-8", errors="ignore").rpartition(")")[2].split()
                if len(stat_tail) >= 2 and stat_tail[1].isdigit():
                    ppid = int(stat_tail[1], 10)
        except OSError:
            pass

        cmd_text = cmdline_raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip().lower()
        proc_records.append((pid, comm, cmd_text, ppid))
        if ppid > 0:
            children_of.setdefault(ppid, []).append(pid)
        if inferred_primary is None and (
            (comm in {"wechat", "weixin"} and "wechatappex" not in cmd_text and "--type=" not in cmd_text)
            or cmd_text == "/opt/wechat/wechat"
        ):
            inferred_primary = pid

    wx_descendants: set[int] = set()
    if inferred_primary is not None:
        stack = list(children_of.get(inferred_primary, ()))
        while stack:
            child = stack.pop()
            if child not in wx_descendants:
                wx_descendants.add(child)
                stack.extend(children_of.get(child, ()))

    prioritized: list[tuple[int, int]] = []
    seen_pids: set[int] = set()

    for pid, comm, cmd_text, _ppid in proc_records:
        combined = f"{comm} {cmd_text}"
        if "python" in combined or "wechat_box" in combined or "tg_bridge" in combined:
            continue
        if "crashpad" in combined:
            continue

        is_primary_wx = bool(
            (primary_wechat_pid is not None and pid == primary_wechat_pid)
            or (
                comm in {"wechat", "weixin"}
                and "wechatappex" not in combined
                and "radiumwmpf" not in combined
                and "--type=" not in cmd_text
            )
            or cmd_text == "/opt/wechat/wechat"
        )
        is_helper = (
            "wechatappex" in combined
            or "radiumwmpf" in combined
            or "qtwebengineprocess" in combined
            or "/opt/wechat/" in cmd_text
            or ".xwechat" in cmd_text
            or pid in wx_descendants
        ) and not is_primary_wx

        if is_helper:
            # Never skip `--type=zygote`: Linux Chromium forks renderers from zygote without execve, leaving
            # trailing `--type=zygote` bytes in `/proc/<pid>/cmdline` when the new argv string is shorter!
            if "--type=gpu-process" in cmd_text and "--type=renderer" not in cmd_text:
                continue
            prio = 0 if ("--type=renderer" in cmd_text or "--type=utility" in cmd_text) else 1
            prioritized.append((prio, pid))
            seen_pids.add(pid)
        elif is_primary_wx and include_primary_wechat:
            prioritized.append((2, pid))
            seen_pids.add(pid)

    if (
        include_primary_wechat
        and primary_wechat_pid
        and primary_wechat_pid > 0
        and primary_wechat_pid not in seen_pids
    ):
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


def _scrub_text_runs_for_binary_probe(buf: bytes) -> bytes:
    """Zero out printable ASCII (`>=20B`) and UTF-16LE (`>=32B`) text spans so URLs never trigger bogus binary seeds."""
    scrubbed = _ASCII_PRINTABLE_RUN_RE.sub(lambda m: b"\x00" * (m.end() - m.start()), buf)
    return _UTF16LE_PRINTABLE_RUN_RE.sub(lambda m: b"\x00" * (m.end() - m.start()), scrubbed)


def _is_chat_xml_copy_without_key(win: bytes) -> bool:
    """Return True if `win` is an ASCII or UTF-16LE `<finderFeed>`/`<mediaList>` XML copy lacking any key tag."""
    win_low = win.lower()
    if any(tag in win_low for tag in (b"finderfeed>", b"<medialist>", b"</medialist>", b"</media>")):
        if not any(k in win_low for k in (b"decode", b"seed", b"enckey")):
            return True
    if any(tag in win_low for tag in _UTF16LE_XML_NOISE_TAGS):
        if not any(k in win_low for k in _UTF16LE_KEY_HINTS):
            return True
    return False


def _bare_number_tier(win: bytes, start: int, end: int) -> int:
    """Prioritize Protobuf length-prefixed, V8 `SeqOneByteString` uint32-prefixed, and delimiter-quoted seeds."""
    tok_len = end - start
    if start >= 2 and win[start - 1] == tok_len:
        return 0
    if start >= 4 and struct.unpack_from("<I", win, start - 4)[0] == tok_len:
        return 0
    prev_b = win[start - 1 : start] if start > 0 else b""
    next_b = win[end : end + 1]
    if prev_b in (b'"', b"'", b">") and next_b in (b'"', b"'", b"<", b",", b"}"):
        return 0
    return 1


def scan_proc_for_channels_key(
    enc_head: bytes,
    *,
    proc_root: Path = Path("/proc"),
    primary_wechat_pid: int | None = None,
    include_primary_wechat: bool = True,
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
    window_bytes: int = 8192,
    max_candidates: int = 1000,
    max_tagged_candidates: int = 1000,
    max_duration_sec: float | None = None,
    should_abort: Callable[[], bool] | None = None,
    stats_out: dict[str, Any] | None = None,
) -> str | bytes | None:
    """Scan read-only `/proc/<pid>/mem` of `WeChatAppEx` and `wechat` for a verified `decode_key` or 128K keystream."""
    t0 = time.monotonic()
    deadline = (t0 + max(0.0, float(max_duration_sec))) if max_duration_sec is not None else None
    if stats_out is not None:
        stats_out.clear()
    if len(enc_head) < 12:
        return None

    pids = discover_channels_pids(
        proc_root,
        primary_wechat_pid=primary_wechat_pid,
        include_primary_wechat=include_primary_wechat,
    )
    root = Path(proc_root)
    pid_comms: dict[int, str] = {}
    for pid in pids:
        try:
            comm_p = root / str(pid) / "comm"
            if comm_p.is_file():
                pid_comms[pid] = comm_p.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            pass
    if not pids:
        if stats_out is not None:
            stats_out.update({"pids": [], "pid_comms": {}, "elapsed_ms": 0})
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
    pid_anchor_evals = 0
    bytes_read_total = 0
    regions_scanned = 0
    regions_skipped_zero_rss = 0
    total_rss_kb_seen = 0
    truncated_by_budget = False
    eff_win = max(512, int(window_bytes))
    back_win = min(4096, eff_win)
    overlap = max(512, min(eff_win + 512, 16384))
    eff_chunk = max(65536, int(chunk_size))

    def _budget_exceeded() -> bool:
        nonlocal truncated_by_budget
        if should_abort is not None and should_abort():
            truncated_by_budget = True
            return True
        if deadline is not None and time.monotonic() >= deadline:
            truncated_by_budget = True
            return True
        return False

    def _record_stats() -> None:
        if stats_out is not None:
            stats_out.update(
                {
                    "pids": pids,
                    "pid_comms": pid_comms,
                    "regions_scanned": regions_scanned,
                    "regions_skipped_zero_rss": regions_skipped_zero_rss,
                    "rss_mb": round(total_rss_kb_seen / 1024.0, 1),
                    "read_mb": round(bytes_read_total / (1024.0 * 1024.0), 1),
                    "tagged_evals": tagged_evals,
                    "anchor_evals": anchor_evals,
                    "truncated_by_budget": truncated_by_budget,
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
        nonlocal anchor_evals, pid_anchor_evals
        if cand_u64 is None or cand_u64 in tested or pid_anchor_evals >= max_candidates:
            return None
        tested.add(cand_u64)
        anchor_evals += 1
        pid_anchor_evals += 1
        if verify_isaac64_seed(enc_head, cand_u64, is_video=is_video):
            return str(cand_u64)
        return None

    def _scan_anchor_window(win: bytes, anchor_offsets_in_win: list[int]) -> str | None:
        for m in _ASCII_TAGGED_KEY_RE.finditer(win):
            hit = _check_tagged_seed(parse_isaac64_seed_u64(m.group(1).decode("ascii", errors="ignore")))
            if hit is not None:
                return hit
        for u in _iter_utf16le_tagged_seeds(win):
            hit = _check_tagged_seed(u)
            if hit is not None:
                return hit

        if pid_anchor_evals >= max_candidates:
            return None

        if _is_chat_xml_copy_without_key(win):
            return None

        # Order bare ASCII/UTF-16LE numbers by structural priority (Protobuf/V8/JSON-quoted first) then distance
        bare_candidates: list[tuple[int, int, int]] = []
        for m in _ASCII_BARE_NUM_RE.finditer(win):
            u = parse_isaac64_seed_u64(m.group(0).decode("ascii", errors="ignore"))
            if u is not None and u not in tested:
                dist = min(abs(m.start() - a_off) for a_off in anchor_offsets_in_win)
                tier = _bare_number_tier(win, m.start(), m.end())
                bare_candidates.append((tier, dist, u))
        for m in _UTF16LE_BARE_NUM_RE.finditer(win):
            u = parse_isaac64_seed_u64(_decode_utf16le_digits(m.group(0)))
            if u is not None and u not in tested:
                dist = min(abs(m.start() - a_off) for a_off in anchor_offsets_in_win)
                bare_candidates.append((1, dist, u))
        bare_candidates.sort(key=lambda item: (item[0], item[1]))
        for _tier, _dist, u in bare_candidates[:40]:
            hit = _check_anchor_seed(u)
            if hit is not None:
                return hit

        # Tight `±256` byte binary neighborhood per anchor with ASCII/UTF-16LE URL runs scrubbed out
        seen_b_ranges: list[tuple[int, int]] = []
        for a_off in anchor_offsets_in_win:
            b0 = max(0, a_off - 256)
            b1 = min(len(win), a_off + 256)
            if seen_b_ranges and b0 <= seen_b_ranges[-1][1]:
                seen_b_ranges[-1] = (seen_b_ranges[-1][0], max(seen_b_ranges[-1][1], b1))
            else:
                seen_b_ranges.append((b0, b1))

        for b0, b1 in seen_b_ranges:
            tight_bin = _scrub_text_runs_for_binary_probe(win[b0:b1])
            if not any(tight_bin):
                continue
            for u in _iter_protobuf_varint_u64s(tight_bin, limit=20):
                hit = _check_anchor_seed(u)
                if hit is not None:
                    return hit
            for u in _iter_binary_numeric_u64s(tight_bin, limit=24):
                hit = _check_anchor_seed(u)
                if hit is not None:
                    return hit
        return None

    for pid in pids:
        if _budget_exceeded():
            break
        pid_anchor_evals = 0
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
                if _budget_exceeded():
                    break
                regions_scanned += 1
                spans = _resolve_region_scan_spans(pid_dir, region, rss_kb=rss_kb)
                for span_start, span_end in spans:
                    if _budget_exceeded():
                        break
                    addr = span_start
                    while addr < span_end:
                        if _budget_exceeded():
                            break
                        to_read = min(eff_chunk, span_end - addr)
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
                                for u in _iter_ascii_tagged_seeds(active):
                                    found = _check_tagged_seed(u)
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

                            # 2. Deduplicated 8 KiB anchor-proximity windows (`md5`, `encfilekey`, `objectId`, `stodownload`)
                            if pid_anchor_evals < max_candidates and anchors:
                                raw_hits: list[tuple[int, int, int]] = []
                                act_len = len(active)
                                for anchor in anchors:
                                    pos = 0
                                    a_len = len(anchor)
                                    while True:
                                        idx = active.find(anchor, pos)
                                        if idx == -1:
                                            break
                                        pos = idx + a_len
                                        w0 = max(0, idx - back_win)
                                        w1 = min(act_len, idx + a_len + eff_win)
                                        raw_hits.append((w0, w1, idx))

                                if raw_hits:
                                    raw_hits.sort(key=lambda item: item[0])
                                    merged_wins: list[tuple[int, int, list[int]]] = []
                                    for w0, w1, a_idx in raw_hits:
                                        if merged_wins and w0 <= merged_wins[-1][1]:
                                            prev_w0, prev_w1, prev_offs = merged_wins[-1]
                                            prev_offs.append(a_idx)
                                            merged_wins[-1] = (prev_w0, max(prev_w1, w1), prev_offs)
                                        else:
                                            merged_wins.append((w0, w1, [a_idx]))

                                    for w0, w1, abs_offs in merged_wins:
                                        if pid_anchor_evals >= max_candidates:
                                            break
                                        rel_offs = [off - w0 for off in abs_offs]
                                        found = _scan_anchor_window(active[w0:w1], rel_offs)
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

                        if addr + len(chunk) >= span_end:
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
