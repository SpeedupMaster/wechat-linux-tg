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

import codecs
import logging
import math
import os
import re
import struct
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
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
_ASCII_STODOWNLOAD_NEEDLE = b"stodownload"
_UTF16LE_STODOWNLOAD_NEEDLE = "stodownload".encode("utf-16le")

_NORM_VIDEO_URL_RE = re.compile(
    rb"https?://[A-Za-z0-9.:-]+/(?![A-Za-z0-9./_-]*(?:20304|20350)/)[A-Za-z0-9./_-]*(?:stodownload|snsvideodownload)\?[A-Za-z0-9%_=&.+~:-]+"
)
_PRECEDING_THUMB_KEY_RE = re.compile(
    rb"""(?:thumb|cover)[A-Za-z_]*(?:%[0-9a-fA-F]{2}|\s|[\\:=><"']){1,20}$""",
    re.IGNORECASE,
)
_NORM_URL_TOKEN_RE = re.compile(
    rb"""(?<![A-Za-z_])(?:full_?url_?token|url_?token)(?:%[0-9a-fA-F]{2}|\s|[\\:=><"']){1,20}(&?token=[A-Za-z0-9%_=&.+~:-]+)""",
    re.IGNORECASE,
)
_NORM_BARE_AMP_TOKEN_RE = re.compile(rb"(?<![A-Za-z0-9])(&token=[A-Za-z0-9%_=&.+~:-]{16,})")
_NORM_OBJECT_ID_RE = re.compile(
    rb"""(?:object_?id|"id"|'id'|\\"id\\")(?:%[0-9a-fA-F]{2}|\s|[\\:=><"']){1,20}(-?[1-9][0-9]{11,19})(?![0-9])""",
    re.IGNORECASE,
)
_ESCAPED_SLASH_RE = re.compile(rb"\\+/")
_ESCAPED_AMP_RE = re.compile(rb"\\+u0026", re.IGNORECASE)
_ESCAPED_EQ_RE = re.compile(rb"\\+u003d", re.IGNORECASE)
_ESCAPED_QMARK_RE = re.compile(rb"\\+u003f", re.IGNORECASE)


@dataclass(frozen=True)
class ChannelsStreamCandidate:
    """Candidate `(raw_url, token, candidate_seeds)` extracted from WeChatAppEx / WeChat memory."""

    raw_url: str
    token: str
    seeds: tuple[int, ...]
    affinity: int = 0
    matched_feed_anchor: bool = False
    has_tagged_seed: bool = False


def _wx_channels_ctl_error_handler(exc: UnicodeError) -> tuple[bytes, int]:
    return (b"\x1f" * (exc.end - exc.start), exc.end)


codecs.register_error("wx_channels_ctl", _wx_channels_ctl_error_handler)
_ASCII_COLLAPSE_TRANS = bytes(0 if b == 0 else (b if 0x20 <= b <= 0x7E else 0x1F) for b in range(256))
_MAX_STREAM_CANDIDATES = 64


def _detect_page_size() -> int:
    sysconf = getattr(os, "sysconf", None)
    if callable(sysconf):
        try:
            val = int(sysconf("SC_PAGE_SIZE"))
            if val >= 4096 and (val & (val - 1)) == 0:
                return val
        except (ValueError, OSError):
            pass
    return 4096


_RSS_LINE_RE = re.compile(r"^Rss:\s*(\d+)\s*kB", re.IGNORECASE)
_HEX_FIRST_CHARS = frozenset("0123456789abcdefABCDEF")
_PAGE_SIZE = _detect_page_size()
_ZERO_64K = b"\x00" * 65536
_ZERO_4M = b"\x00" * (4 * 1024 * 1024)
_PAGEMAP_MIN_VMA_BYTES = 256 * 1024  # 256 KiB
_PAGEMAP_BLOCK_BYTES = 65536  # 64 KiB (16 pages = 128 pagemap bytes)
_PAGEMAP_COALESCE_GAP_BYTES = 256 * 1024  # Merge resident blocks separated by <= 256 KiB to cut lseek/read syscalls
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


def _is_fast_primary_heap_path(pathname: str) -> bool:
    p = pathname.strip()
    return ("partition_alloc" in p) or (p == "[heap]")


def _region_scan_priority(region: MemoryRegion) -> tuple[int, int]:
    path = region.pathname.strip()
    if "partition_alloc" in path:
        return (0, region.start)
    if path == "[heap]":
        return (1, region.start)
    if path == "" or path.startswith("[anon"):
        return (2, region.start)
    return (3, region.start)


def _parse_candidate_regions_with_smaps(
    pid_dir: Path,
    *,
    partition_alloc_only: bool = False,
) -> tuple[list[tuple[MemoryRegion, int | None]], int, int]:
    """Parse candidate regions from `/proc/<pid>/smaps` (skipping `Rss: 0 kB` and `.so` files), falling back to `maps`.

    Prioritizes `[anon:partition_alloc]` VMAs first because Linux WeChat 4.x stores `H5ExtTransfer` /
    `pc_findergetcommentdetail` JSON (`url`, `decode_key`, `url_token`) in tiny `[anon:partition_alloc]` regions.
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
            if partition_alloc_only and not _is_fast_primary_heap_path(cur_region.pathname):
                return
            if cur_rss is not None and cur_rss <= 0:
                skipped_zero += 1
                return
            if cur_rss is not None:
                total_rss_kb += cur_rss
            parsed.append((cur_region, cur_rss))

        for line in smaps_text.splitlines():
            if line and line[0] in _HEX_FIRST_CHARS and "-" in line[:24]:
                hdr_list = parse_proc_maps(line)
                if hdr_list:
                    _commit_current()
                    cur_region = hdr_list[0]
                    cur_rss = None
                    continue
            if cur_region is not None and cur_rss is None and line.startswith(("Rss:", "rss:")):
                m_rss = _RSS_LINE_RE.match(line)
                if m_rss:
                    cur_rss = int(m_rss.group(1), 10)
        _commit_current()
        if parsed or skipped_zero > 0:
            parsed.sort(key=lambda item: _region_scan_priority(item[0]))
            return parsed, total_rss_kb, skipped_zero

    maps_path = pid_dir / "maps"
    try:
        maps_text = maps_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], 0, 0
    fallback = [
        (r, None)
        for r in parse_proc_maps(maps_text)
        if _is_channels_candidate_region(r) and (not partition_alloc_only or _is_fast_primary_heap_path(r.pathname))
    ]
    fallback.sort(key=lambda item: _region_scan_priority(item[0]))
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
                if spans and b_start <= spans[-1][1] + _PAGEMAP_COALESCE_GAP_BYTES:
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
        has_cmdline_file = False
        ppid = 0
        proc_state = ""
        try:
            comm_p = entry / "comm"
            if comm_p.is_file():
                comm = comm_p.read_text(encoding="utf-8", errors="ignore").strip().lower()
        except OSError:
            pass
        try:
            cmd_p = entry / "cmdline"
            if cmd_p.is_file():
                has_cmdline_file = True
                cmdline_raw = cmd_p.read_bytes()
        except OSError:
            pass
        try:
            stat_p = entry / "stat"
            if stat_p.is_file():
                stat_tail = stat_p.read_text(encoding="utf-8", errors="ignore").rpartition(")")[2].split()
                if stat_tail:
                    proc_state = stat_tail[0]
                if len(stat_tail) >= 2 and stat_tail[1].isdigit():
                    ppid = int(stat_tail[1], 10)
        except OSError:
            pass
        if proc_state in {"Z", "X", "x"}:
            continue
        if not proc_state:
            try:
                status_p = entry / "status"
                if status_p.is_file():
                    for st_line in status_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                        if st_line.startswith("State:"):
                            st_val = st_line.partition(":")[2].strip()
                            if st_val[:1] in {"Z", "X", "x"}:
                                proc_state = st_val[:1]
                            break
            except OSError:
                pass
            if proc_state in {"Z", "X", "x"}:
                continue

        cmd_text = cmdline_raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip().lower()
        if has_cmdline_file and not cmd_text:
            continue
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
        # Only skip the crashpad daemon itself — NEVER `"crashpad" in combined`, because every Linux Chromium
        # child (`--type=renderer`, `--type=utility`, `--type=zygote`) carries `--crashpad-handler-pid=<N>`!
        # Note: Linux truncates `/proc/<pid>/comm` to 15 chars (`"crashpad_handler"` -> `"crashpad_handle"`).
        is_crashpad_daemon = (
            comm.startswith(("chrome_crashpad", "crashpad_handl"))
            or "crashpad_handler" in cmd_text
            or "--type=crashpad-handler" in cmd_text
        )
        if is_crashpad_daemon:
            continue

        # Skip unrelated WeChat sidecar helpers (`wxocr`, `wxplayer`, `wxutility`) that never hold Channels keys
        if comm in {"wxocr", "wxplayer", "wxutility"}:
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
        is_appex = "wechatappex" in combined or "radiumwmpf" in combined or "qtwebengineprocess" in combined
        is_helper = (
            is_appex
            or "/opt/wechat/" in cmd_text
            or ".xwechat" in cmd_text
            or pid in wx_descendants
        ) and not is_primary_wx

        if is_helper:
            # Never skip `--type=zygote`: Linux Chromium forks renderers from zygote without execve, leaving
            # trailing `--type=zygote` bytes in `/proc/<pid>/cmdline` when the new argv string is shorter!
            if "--type=gpu-process" in cmd_text and "--type=renderer" not in cmd_text:
                continue
            if is_appex and "--type=renderer" in cmd_text:
                prio = 0
            elif is_appex and (("--type=utility" in cmd_text and "network" in cmd_text) or "--type=" not in cmd_text):
                prio = 1
            elif is_appex and "--type=utility" in cmd_text:
                prio = 2
            elif is_appex:
                prio = 3
            else:
                prio = 4
            prioritized.append((prio, pid))
            seen_pids.add(pid)
        elif is_primary_wx and include_primary_wechat:
            prioritized.append((5, pid))
            seen_pids.add(pid)

    if (
        include_primary_wechat
        and primary_wechat_pid
        and primary_wechat_pid > 0
        and primary_wechat_pid not in seen_pids
    ):
        prioritized.append((5, int(primary_wechat_pid)))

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
    title: str = "",
    author: str = "",
) -> tuple[list[bytes], set[int]]:
    """Build byte anchors (ASCII, UTF-16LE, `<Q` + signed/unsigned `object_id`, CDN path) and ignored metadata ints."""
    anchors: list[bytes] = []
    ignored: set[int] = {0, 131072}

    def _add_str_anchor(token: str, *, min_len: int = 8) -> None:
        clean = token.strip()
        if len(clean) < min_len:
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
            _add_str_anchor(str(oid_u64))
            oid_s64 = oid_u64 - (1 << 64) if oid_u64 >= (1 << 63) else oid_u64
            _add_str_anchor(str(oid_s64))
            oid_le = struct.pack("<Q", oid_u64)
            if oid_le not in anchors:
                anchors.append(oid_le)

    clean_nonce = (object_nonce_id or "").strip().split("_", 1)[0].strip()
    if len(clean_nonce) >= 10:
        _add_str_anchor(clean_nonce)
        nonce_u64 = parse_isaac64_seed_u64(clean_nonce)
        if nonce_u64 is not None:
            ignored.add(nonce_u64)

    clean_title = (title or "").strip()
    if len(clean_title) >= 4:
        _add_str_anchor(clean_title[:24], min_len=4)
    clean_author = (author or "").strip()
    if len(clean_author) >= 3:
        _add_str_anchor(clean_author[:20], min_len=3)

    # Catches fresh `GetFinderObject` media objects even when CDN `encfilekey` & transcode `m=` rotated or `/` is `\/`-escaped
    _add_str_anchor("stodownload")
    _add_str_anchor("251/20302/stodownload")

    for num in (file_size, width, height, int(round(duration_sec))):
        if isinstance(num, int) and num > 0:
            ignored.add(num & _U64_MASK)

    return anchors, ignored


def _normalize_escaped_json_window(buf: bytes) -> bytes:
    """Normalize JSON/JS/XML URL escapes (`\\/`, `\\u0026`, `\\u003d`, `\\u003f`, `&amp;`) without touching `\x00`."""
    out = buf
    if b"\\/" in out:
        out = _ESCAPED_SLASH_RE.sub(b"/", out)
    if b"\\u00" in out or b"\\U00" in out:
        out = _ESCAPED_AMP_RE.sub(b"&", out)
        out = _ESCAPED_EQ_RE.sub(b"=", out)
        out = _ESCAPED_QMARK_RE.sub(b"?", out)
    if b"&amp;" in out:
        out = out.replace(b"&amp;", b"&")
    return out


def _collapse_utf16le_window_to_ascii(u16_buf: bytes) -> bytes:
    """Collapse a 2-byte-aligned UTF-16LE slice to 1-byte ASCII, preserving `\x00\x00` delimiters as `\x00`."""
    if len(u16_buf) < 2:
        return b""
    even_len = len(u16_buf) & ~1
    return (
        u16_buf[:even_len]
        .decode("utf-16le", errors="replace")
        .encode("ascii", errors="wx_channels_ctl")
        .translate(_ASCII_COLLAPSE_TRANS)
    )


def _stream_candidate_rank(cand: ChannelsStreamCandidate) -> tuple[int, int, int, int, int]:
    return (
        1 if cand.matched_feed_anchor else 0,
        1 if cand.has_tagged_seed else 0,
        1 if ".video.qq.com" in cand.raw_url.lower() else 0,
        cand.affinity,
        len(cand.seeds),
    )


def _extract_stream_candidates_from_norm_window(
    norm_win: bytes,
    raw_win: bytes,
    *,
    target_oid_u64: int | None,
    feed_identity_tokens: Sequence[bytes],
    ignored_u64s: set[int],
    input_encfilekey: str,
    out_by_key: dict[tuple[str, str], ChannelsStreamCandidate],
) -> None:
    """Extract `(url, url_token, candidate_seeds)` from a normalized ASCII window, rejecting thumbnails & foreign feeds."""
    for m_url in _NORM_VIDEO_URL_RE.finditer(norm_win):
        prefix_tail = norm_win[max(0, m_url.start() - 40) : m_url.start()]
        if _PRECEDING_THUMB_KEY_RE.search(prefix_tail) is not None:
            continue
        url_b = m_url.group(0).rstrip(b"\\")
        url_low_b = url_b.lower()
        if b"picformat=" in url_low_b or b"wxampicformat=" in url_low_b:
            continue
        if b"finderfeed>" in norm_win[max(0, m_url.start() - 512) : min(len(norm_win), m_url.end() + 512)].lower():
            # Skip unmodified chat `<finderFeed>` XML copies that carry no fresh token/key
            if not any(
                k in norm_win[max(0, m_url.start() - 512) : min(len(norm_win), m_url.end() + 1024)].lower()
                for k in (b"decode", b"seed", b"enckey")
            ):
                continue
        url_str = url_b.decode("ascii", errors="ignore").strip()
        if not url_str:
            continue

        # Isolate the contiguous null-delimited string/buffer containing this URL so adjacent V8 strings don't bleed in
        seg_start = max(0, m_url.start() - 24576)
        prev_nul = norm_win.rfind(b"\x00", seg_start, m_url.start())
        if prev_nul != -1:
            seg_start = prev_nul + 1
        seg_end = min(len(norm_win), m_url.end() + 20480)
        next_nul = norm_win.find(b"\x00", m_url.end(), seg_end)
        if next_nul != -1:
            seg_end = next_nul

        # Bound per-media-object forward scan at the next `"media":[` or `},{"url":` sibling item
        obj_end = seg_end
        for sep_tok in (b'"media":[', b'},{"url":', b'\\"media\\":['):
            sep_idx = norm_win.find(sep_tok, m_url.end(), obj_end)
            if sep_idx != -1:
                obj_end = sep_idx

        # Bound feed header backward at previous feed's media end so adjacent cached feeds don't bleed IDs
        hdr_start = seg_start
        for prev_tok in (
            b'"decode_key"',
            b'\\"decode_key\\"',
            b'"url_token"',
            b'\\"url_token\\"',
            b"20302/stodownload?",
            b"</finderFeed>",
            b"</finderfeed>",
        ):
            prev_idx = norm_win.rfind(prev_tok, hdr_start, m_url.start())
            if prev_idx != -1:
                hdr_start = max(hdr_start, prev_idx + len(prev_tok))

        seg_before = norm_win[hdr_start : m_url.start()]
        seg_full = norm_win[hdr_start:obj_end]

        matched_feed = False
        affinity = 0
        before_oids = [
            u
            for mo in _NORM_OBJECT_ID_RE.finditer(seg_before)
            if (u := parse_isaac64_seed_u64(mo.group(1).decode("ascii", errors="ignore"))) is not None
        ]
        after_oids = (
            [
                u
                for mo in _NORM_OBJECT_ID_RE.finditer(norm_win[m_url.end() : obj_end])
                if (u := parse_isaac64_seed_u64(mo.group(1).decode("ascii", errors="ignore"))) is not None
            ]
            if not before_oids
            else []
        )
        header_oids = before_oids if before_oids else after_oids
        if header_oids and target_oid_u64 is not None:
            if target_oid_u64 not in header_oids:
                # Explicitly belongs to a DIFFERENT Channels feed cached in WeChat / WeChatAppEx memory!
                continue
            matched_feed = True
            affinity += 200

        if not matched_feed and feed_identity_tokens:
            if any(tok in seg_full or tok in raw_win for tok in feed_identity_tokens):
                matched_feed = True
                affinity += 120

        # Resolve `url_token` when `token=` is not already embedded in `url_str`.
        # Real WeChat 4.x `pc_findergetcommentdetail` JSON puts `spec:[...]` + `thumb_url` (~4.3 KiB)
        # between `"url"` and `"decode_key"` / `"url_token"`, so scan up to +16 KiB within `obj_end`.
        url_parts = urlsplit(url_str)
        q_dict = dict(parse_qsl(url_parts.query, keep_blank_values=True))
        cand_efk = q_dict.get("encfilekey", "").strip()
        tok_str = ""
        if not q_dict.get("token"):
            tok_search = norm_win[max(seg_start, m_url.start() - 512) : min(obj_end, m_url.end() + 16384)]
            m_tok = _NORM_URL_TOKEN_RE.search(tok_search)
            if m_tok is not None:
                tok_str = m_tok.group(1).rstrip(b"\\").decode("ascii", errors="ignore").strip()
            else:
                m_bare_tok = _NORM_BARE_AMP_TOKEN_RE.search(
                    norm_win[m_url.end() : min(obj_end, m_url.end() + 512)]
                )
                if m_bare_tok is not None:
                    tok_str = m_bare_tok.group(1).rstrip(b"\\").decode("ascii", errors="ignore").strip()

        if not q_dict.get("token") and not tok_str:
            continue
        if url_parts.netloc.lower().endswith(".video.qq.com"):
            affinity += 30
        if input_encfilekey and cand_efk and cand_efk == input_encfilekey:
            affinity += 40

        # Collect nearby candidate `decode_key` seeds ordered by proximity inside this media object
        key_lo = max(seg_start, m_url.start() - 2048)
        key_hi = min(obj_end, m_url.end() + 16384)
        key_span = norm_win[key_lo:key_hi]
        url_rel_lo = m_url.start() - key_lo
        url_rel_hi = m_url.end() - key_lo

        scored_seeds: list[tuple[int, int, int]] = []
        seen_s: set[int] = set()
        for mk in _ASCII_TAGGED_KEY_RE.finditer(key_span):
            u = parse_isaac64_seed_u64(mk.group(1).decode("ascii", errors="ignore"))
            if u is not None and u not in ignored_u64s and u not in seen_s:
                seen_s.add(u)
                dist = (
                    url_rel_lo - mk.end()
                    if mk.end() <= url_rel_lo
                    else (mk.start() - url_rel_hi if mk.start() >= url_rel_hi else 0)
                )
                scored_seeds.append((0, max(0, dist), u))
        has_tagged_seed = bool(scored_seeds)

        bare_lo = max(0, m_url.start() - 512)
        bare_hi = min(len(norm_win), m_url.end() + 1024)
        bare_span = norm_win[bare_lo:bare_hi]
        for mb in _ASCII_BARE_NUM_RE.finditer(bare_span):
            if bare_lo + mb.start() >= m_url.start() and bare_lo + mb.end() <= m_url.end():
                continue
            u = parse_isaac64_seed_u64(mb.group(0).decode("ascii", errors="ignore"))
            if u is not None and u not in ignored_u64s and u not in seen_s:
                seen_s.add(u)
                dist = abs((bare_lo + mb.start()) - m_url.end())
                tier = 1 + _bare_number_tier(bare_span, mb.start(), mb.end())
                scored_seeds.append((tier, dist, u))

        scored_seeds.sort(key=lambda item: (item[0], item[1]))
        cand_seeds = tuple(u for _t, _d, u in scored_seeds[:8])
        if has_tagged_seed:
            affinity += 80
        elif cand_seeds:
            affinity += 25

        dedup_key = (cand_efk or url_str, tok_str)
        existing = out_by_key.get(dedup_key)
        if existing is None:
            new_cand = ChannelsStreamCandidate(
                raw_url=url_str,
                token=tok_str,
                seeds=cand_seeds,
                affinity=affinity,
                matched_feed_anchor=matched_feed,
                has_tagged_seed=has_tagged_seed,
            )
            if len(out_by_key) < _MAX_STREAM_CANDIDATES:
                out_by_key[dedup_key] = new_cand
            else:
                worst_key = min(out_by_key, key=lambda k: _stream_candidate_rank(out_by_key[k]))
                if _stream_candidate_rank(new_cand) > _stream_candidate_rank(out_by_key[worst_key]):
                    del out_by_key[worst_key]
                    out_by_key[dedup_key] = new_cand
        else:
            merged_seeds = list(existing.seeds)
            for s in cand_seeds:
                if s not in merged_seeds and len(merged_seeds) < 10:
                    merged_seeds.append(s)
            out_by_key[dedup_key] = ChannelsStreamCandidate(
                raw_url=existing.raw_url,
                token=existing.token or tok_str,
                seeds=tuple(merged_seeds),
                affinity=max(existing.affinity, affinity),
                matched_feed_anchor=existing.matched_feed_anchor or matched_feed,
                has_tagged_seed=existing.has_tagged_seed or has_tagged_seed,
            )


def _collect_slice_stream_candidates(
    active: bytes,
    *,
    target_oid_u64: int | None,
    feed_identity_tokens: Sequence[bytes],
    ignored_u64s: set[int],
    input_encfilekey: str,
    out_by_key: dict[tuple[str, str], ChannelsStreamCandidate],
) -> None:
    """Fast C-level prefiltered extraction of `20302/stodownload` streams with merged intervals (no overlapping re-parses)."""
    act_len = len(active)
    # 1. ASCII / UTF-8 / escaped `resp_json`: merge overlapping windows before regex normalization
    ascii_spans: list[tuple[int, int]] = []
    pos = 0
    needle_len = len(_ASCII_STODOWNLOAD_NEEDLE)
    while True:
        idx = active.find(_ASCII_STODOWNLOAD_NEEDLE, pos)
        if idx == -1:
            break
        w0 = max(0, idx - 24576)
        w1 = min(act_len, idx + 24576)
        if ascii_spans and w0 <= ascii_spans[-1][1]:
            ascii_spans[-1] = (ascii_spans[-1][0], max(ascii_spans[-1][1], w1))
        else:
            ascii_spans.append((w0, w1))
        pos = idx + needle_len

    for w0, w1 in ascii_spans:
        raw_win = active[w0:w1]
        norm_win = _normalize_escaped_json_window(raw_win)
        _extract_stream_candidates_from_norm_window(
            norm_win,
            raw_win,
            target_oid_u64=target_oid_u64,
            feed_identity_tokens=feed_identity_tokens,
            ignored_u64s=ignored_u64s,
            input_encfilekey=input_encfilekey,
            out_by_key=out_by_key,
        )

    # 2. V8 / Qt UTF-16LE strings: merge overlapping windows per byte-alignment parity before C-speed collapse
    u16_spans_by_parity: tuple[list[tuple[int, int]], list[tuple[int, int]]] = ([], [])
    pos = 0
    u16_needle_len = len(_UTF16LE_STODOWNLOAD_NEEDLE)
    while True:
        idx = active.find(_UTF16LE_STODOWNLOAD_NEEDLE, pos)
        if idx == -1:
            break
        parity = idx & 1
        w0 = max(parity, idx - 49152)
        if (w0 & 1) != parity:
            w0 += 1
        w1 = min(act_len, idx + 49152)
        if ((w1 - w0) & 1) != 0:
            w1 -= 1
        if w1 > w0 + 32:
            spans = u16_spans_by_parity[parity]
            if spans and w0 <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], w1))
            else:
                spans.append((w0, w1))
        pos = idx + u16_needle_len

    for spans in u16_spans_by_parity:
        for w0, w1 in spans:
            raw_u16 = active[w0:w1]
            collapsed = _collapse_utf16le_window_to_ascii(raw_u16)
            norm_win = _normalize_escaped_json_window(collapsed)
            _extract_stream_candidates_from_norm_window(
                norm_win,
                raw_u16,
                target_oid_u64=target_oid_u64,
                feed_identity_tokens=feed_identity_tokens,
                ignored_u64s=ignored_u64s,
                input_encfilekey=input_encfilekey,
                out_by_key=out_by_key,
            )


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
    include_primary_partition_alloc: bool = True,
    raw_url: str = "",
    md5: str = "",
    object_id: str = "",
    object_nonce_id: str = "",
    title: str = "",
    author: str = "",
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
    stream_verifier: Callable[[ChannelsStreamCandidate, tuple[int, ...]], Any] | None = None,
    stats_out: dict[str, Any] | None = None,
) -> Any:
    """Scan read-only `/proc/<pid>/mem` of `WeChatAppEx` and `wechat` for a verified `decode_key`, 128K keystream, or fresh stream."""
    t0 = time.monotonic()
    deadline = (t0 + max(0.0, float(max_duration_sec))) if max_duration_sec is not None else None
    if stats_out is not None:
        stats_out.clear()
    has_enc_head = len(enc_head) >= 12
    if not has_enc_head and stream_verifier is None:
        return None

    pids = discover_channels_pids(
        proc_root,
        primary_wechat_pid=primary_wechat_pid,
        include_primary_wechat=include_primary_wechat,
    )
    root = Path(proc_root)

    # Always scan the tiny (~0.5–2 MiB) `[anon:partition_alloc]` VMAs of the primary `wechat` process
    # FIRST (takes ~10–30ms) because Linux WeChat 4.x `H5ExtTransfer` caches `pc_findergetcommentdetail`
    # JSON (`url`, `decode_key`, `url_token`) directly in `wechat`'s `[anon:partition_alloc]`.
    pa_primary_pid: int | None = None
    if include_primary_partition_alloc:
        if primary_wechat_pid and primary_wechat_pid > 0:
            pa_primary_pid = int(primary_wechat_pid)
        else:
            all_with_primary = discover_channels_pids(proc_root, include_primary_wechat=True)
            for cand_pid in all_with_primary:
                if cand_pid not in pids:
                    pa_primary_pid = cand_pid
                    break

    scan_plan: list[tuple[int, bool]] = []
    if pa_primary_pid is not None:
        scan_plan.append((pa_primary_pid, True))
    for pid in pids:
        scan_plan.append((pid, False))

    pid_comms: dict[int, str] = {}
    for pid, _pa_only in scan_plan:
        if pid in pid_comms:
            continue
        try:
            comm_p = root / str(pid) / "comm"
            if comm_p.is_file():
                pid_comms[pid] = comm_p.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            pass
    if not scan_plan:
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
        title=title,
        author=author,
    )
    target_oid_u64 = parse_isaac64_seed_u64((object_id or "").strip())
    input_efk = ""
    if raw_url:
        for k, v in parse_qsl(urlsplit(raw_url).query, keep_blank_values=True):
            if k.lower() == "encfilekey" and v.strip():
                input_efk = v.strip()
                break
    feed_identity_tokens: list[bytes] = []
    for raw_tok in (
        str(target_oid_u64) if target_oid_u64 is not None else "",
        str(target_oid_u64 - (1 << 64)) if (target_oid_u64 is not None and target_oid_u64 >= (1 << 63)) else "",
        (object_nonce_id or "").strip().split("_", 1)[0].strip(),
        (md5 or "").strip().lower(),
        (title or "").strip()[:24] if len((title or "").strip()) >= 4 else "",
    ):
        if raw_tok and len(raw_tok) >= 4:
            for enc in (raw_tok.encode("utf-8"), raw_tok.encode("utf-16le")):
                if enc not in feed_identity_tokens:
                    feed_identity_tokens.append(enc)
    if target_oid_u64 is not None:
        oid_le_b = struct.pack("<Q", target_oid_u64)
        if oid_le_b not in feed_identity_tokens:
            feed_identity_tokens.append(oid_le_b)

    stream_candidates_by_key: dict[tuple[str, str], ChannelsStreamCandidate] = {}
    all_tagged_seeds_seen: list[int] = []
    seen_tagged_set: set[int] = set()
    tested: set[int] = set(ignored_u64s)
    tagged_evals = 0
    anchor_evals = 0
    pid_anchor_evals = 0
    bytes_read_total = 0
    regions_scanned = 0
    regions_skipped_zero_rss = 0
    total_rss_kb_seen = 0
    truncated_by_budget = False
    open_failed_pids: dict[int, int] = {}
    scanned_pids: dict[int, float] = {}
    eff_win = max(512, int(window_bytes))
    back_win = min(4096, eff_win)
    overlap = max(512, min(max(eff_win + 512, 24576), 32768))
    eff_chunk = max(65536, int(chunk_size))

    def _budget_exceeded(local_deadline: float | None = None) -> bool:
        nonlocal truncated_by_budget
        if should_abort is not None and should_abort():
            truncated_by_budget = True
            return True
        now_t = time.monotonic()
        if deadline is not None and now_t >= deadline:
            truncated_by_budget = True
            return True
        if local_deadline is not None and now_t >= local_deadline:
            return True
        return False

    def _record_stats() -> None:
        if stats_out is not None:
            payload: dict[str, Any] = {
                "pids": pids,
                "pid_comms": pid_comms,
                "scanned_pids": dict(scanned_pids),
                "regions_scanned": regions_scanned,
                "regions_skipped_zero_rss": regions_skipped_zero_rss,
                "rss_mb": round(total_rss_kb_seen / 1024.0, 1),
                "read_mb": round(bytes_read_total / (1024.0 * 1024.0), 1),
                "tagged_evals": tagged_evals,
                "tagged_seeds_seen": len(all_tagged_seeds_seen),
                "anchor_evals": anchor_evals,
                "stream_candidates": len(stream_candidates_by_key),
                "truncated_by_budget": truncated_by_budget,
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000.0)),
            }
            if open_failed_pids:
                payload["open_failed_pids"] = dict(open_failed_pids)
            stats_out.update(payload)

    def _check_tagged_seed(cand_u64: int | None) -> str | None:
        nonlocal tagged_evals
        if cand_u64 is None:
            return None
        if cand_u64 not in ignored_u64s and cand_u64 not in seen_tagged_set and len(all_tagged_seeds_seen) < 64:
            seen_tagged_set.add(cand_u64)
            all_tagged_seeds_seen.append(cand_u64)
        if not has_enc_head or cand_u64 in tested or tagged_evals >= max_tagged_candidates:
            return None
        tested.add(cand_u64)
        tagged_evals += 1
        if verify_isaac64_seed(enc_head, cand_u64, is_video=is_video):
            return str(cand_u64)
        return None

    def _check_anchor_seed(cand_u64: int | None) -> str | None:
        nonlocal anchor_evals, pid_anchor_evals
        if not has_enc_head or cand_u64 is None or cand_u64 in tested or pid_anchor_evals >= max_candidates:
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

    cached_pid_spans: list[tuple[int, list[tuple[int, int]]]] = []
    verified_stream_keys: set[tuple[str, str]] = set()
    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)

    def _verify_new_stream_candidates(*, limit: int = 8) -> Any:
        if stream_verifier is None or not stream_candidates_by_key:
            return None
        ordered_cands = sorted(
            (
                (k, c)
                for k, c in stream_candidates_by_key.items()
                if k not in verified_stream_keys
            ),
            key=lambda item: _stream_candidate_rank(item[1]),
            reverse=True,
        )
        shared_tagged = tuple(all_tagged_seeds_seen)
        for cand_key, cand in ordered_cands[:limit]:
            if should_abort is not None and should_abort():
                break
            verified_stream_keys.add(cand_key)
            verified_override = stream_verifier(cand, shared_tagged)
            if verified_override is not None:
                _record_stats()
                logger.info(
                    "Recovered Channels paired CDN stream + decode_key from memory (matched_anchor=%s, affinity=%d, stats=%s)",
                    cand.matched_feed_anchor,
                    cand.affinity,
                    stats_out,
                )
                return verified_override
        return None

    # Phase 1: Ultra-fast tagged `decode_key` + 128K keystream + paired `stodownload` sweep across ALL PIDs first.
    # Primary `wechat` `[anon:partition_alloc]` runs first (~10-30ms), then renderers & NetworkService with fair slices.
    for plan_idx, (pid, pa_only) in enumerate(scan_plan):
        if _budget_exceeded():
            break
        pid_dir = root / str(pid)
        regions_with_rss, pid_rss_kb, pid_skipped = _parse_candidate_regions_with_smaps(
            pid_dir,
            partition_alloc_only=pa_only,
        )
        total_rss_kb_seen += pid_rss_kb
        regions_skipped_zero_rss += pid_skipped
        if not regions_with_rss:
            continue

        pid_local_deadline: float | None = None
        if deadline is not None and len(scan_plan) > 1 and not pa_only:
            rem_total = max(0.0, deadline - time.monotonic())
            rem_pids = max(1, len(scan_plan) - plan_idx)
            # Fair per-PID cap (at least 0.55s, reserving room for remaining PIDs)
            pid_local_deadline = min(deadline, time.monotonic() + max(0.55, (rem_total * 0.85) / rem_pids))

        pid_spans: list[tuple[int, int]] = []
        pid_bytes_read = 0
        mem_path = pid_dir / "mem"
        mem_fd = -1
        try:
            mem_fd = os.open(str(mem_path), open_flags)
            for region, rss_kb in regions_with_rss:
                if _budget_exceeded(pid_local_deadline):
                    break
                regions_scanned += 1
                spans = _resolve_region_scan_spans(pid_dir, region, rss_kb=rss_kb)
                for span_start, span_end in spans:
                    if _budget_exceeded(pid_local_deadline):
                        break
                    if not pa_only:
                        pid_spans.append((span_start, span_end))
                    addr = span_start
                    while addr < span_end:
                        if _budget_exceeded(pid_local_deadline):
                            break
                        to_read = min(eff_chunk, span_end - addr)
                        try:
                            os.lseek(mem_fd, addr, os.SEEK_SET)
                            chunk = os.read(mem_fd, to_read)
                        except OSError:
                            break
                        if not chunk:
                            break
                        clen = len(chunk)
                        bytes_read_total += clen
                        pid_bytes_read += clen

                        active, active_off = _trim_zero_64k_edges(chunk)
                        if active:
                            # 1. Immediate high-precision tagged `decode_key` / `\"decode_key\"` / `seed` literals
                            if tagged_evals < max_tagged_candidates:
                                for u in _iter_ascii_tagged_seeds(active):
                                    found = _check_tagged_seed(u)
                                    if found is not None:
                                        scanned_pids[pid] = round(
                                            scanned_pids.get(pid, 0.0) + pid_bytes_read / (1024.0 * 1024.0), 1
                                        )
                                        _record_stats()
                                        logger.info(
                                            "Recovered Channels decode_key via tagged literal (pid=%d, pa_only=%s, stats=%s)",
                                            pid,
                                            pa_only,
                                            stats_out,
                                        )
                                        return found
                                for u in _iter_utf16le_tagged_seeds(active):
                                    found = _check_tagged_seed(u)
                                    if found is not None:
                                        scanned_pids[pid] = round(
                                            scanned_pids.get(pid, 0.0) + pid_bytes_read / (1024.0 * 1024.0), 1
                                        )
                                        _record_stats()
                                        logger.info(
                                            "Recovered Channels decode_key via UTF-16LE tagged literal (pid=%d, pa_only=%s, stats=%s)",
                                            pid,
                                            pa_only,
                                            stats_out,
                                        )
                                        return found

                            # 2. Direct 131,072-byte ISAAC-64 keystream buffer (`Uint8Array` or WASM `WxIsaac64`)
                            if is_video and has_enc_head and not pa_only:
                                raw_ks = _try_extract_direct_video_keystream(
                                    mem_fd,
                                    chunk_base_addr=addr,
                                    active_slice=active,
                                    active_offset=active_off,
                                    enc_head=enc_head,
                                )
                                if raw_ks is not None:
                                    scanned_pids[pid] = round(
                                        scanned_pids.get(pid, 0.0) + pid_bytes_read / (1024.0 * 1024.0), 1
                                    )
                                    _record_stats()
                                    logger.info(
                                        "Recovered Channels 128 KiB ISAAC-64 keystream directly from memory (pid=%d, stats=%s)",
                                        pid,
                                        stats_out,
                                    )
                                    return raw_ks

                            # 3. Collect paired `(url, url_token, decode_key)` streams when WeChatAppEx / WeChat rotated `encfilekey`
                            if is_video and stream_verifier is not None:
                                _collect_slice_stream_candidates(
                                    active,
                                    target_oid_u64=target_oid_u64,
                                    feed_identity_tokens=feed_identity_tokens,
                                    ignored_u64s=ignored_u64s,
                                    input_encfilekey=input_efk,
                                    out_by_key=stream_candidates_by_key,
                                )

                        if addr + clen >= span_end:
                            break
                        step = max(1, clen - overlap)
                        addr += step
        except OSError as exc:
            open_failed_pids[pid] = int(exc.errno) if exc.errno is not None else -1
            continue
        finally:
            if mem_fd >= 0:
                try:
                    os.close(mem_fd)
                except OSError:
                    pass

        scanned_pids[pid] = round(scanned_pids.get(pid, 0.0) + pid_bytes_read / (1024.0 * 1024.0), 1)
        if pid_spans:
            cached_pid_spans.append((pid, pid_spans))

        # Immediately verify any newly discovered paired `(url, url_token, decode_key)` stream from this PID!
        hit_stream = _verify_new_stream_candidates(limit=8 if pa_only else 10)
        if hit_stream is not None:
            return hit_stream

    # Verify any remaining unverified stream candidates with the full cross-PID `all_tagged_seeds_seen` pool
    hit_stream = _verify_new_stream_candidates(limit=12)
    if hit_stream is not None:
        return hit_stream

    # Phase 2: Deep anchor-proximity & binary protobuf/V8 HeapNumber sweep (only if Phase 1 didn't recover key)
    if has_enc_head and anchors and not _budget_exceeded():
        for pid, pid_spans in cached_pid_spans:
            if _budget_exceeded():
                break
            pid_anchor_evals = 0
            mem_path = root / str(pid) / "mem"
            mem_fd = -1
            try:
                mem_fd = os.open(str(mem_path), open_flags)
                for span_start, span_end in pid_spans:
                    if _budget_exceeded() or pid_anchor_evals >= max_candidates:
                        break
                    addr = span_start
                    while addr < span_end:
                        if _budget_exceeded() or pid_anchor_evals >= max_candidates:
                            break
                        to_read = min(eff_chunk, span_end - addr)
                        try:
                            os.lseek(mem_fd, addr, os.SEEK_SET)
                            chunk = os.read(mem_fd, to_read)
                        except OSError:
                            break
                        if not chunk:
                            break
                        clen = len(chunk)
                        active, _active_off = _trim_zero_64k_edges(chunk)
                        if active:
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

                        if addr + clen >= span_end:
                            break
                        step = max(1, clen - overlap)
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
