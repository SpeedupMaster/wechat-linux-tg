"""Incremental mtime-indexed media file locator replacing recursive `rglob('*')` scans."""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_SKIP_EXTENSIONS = frozenset(
    {
        ".db",
        ".db-wal",
        ".db-shm",
        ".sqlite",
        ".json",
        ".temp",
        ".tmp",
        ".part",
        ".crdownload",
        ".downloading",
        ".aria2",
        ".dl",
    }
)
_HEX32_RE = re.compile(r"[0-9a-f]{32}")
_RECENT_DIR_WINDOW_NS = 50_000_000  # 50ms guard for coarse-clock filesystems


@dataclass
class _DirSnapshot:
    mtime_ns: int
    files: tuple[Path, ...]
    subdirs: tuple[Path, ...]


def _is_nonempty_file(path: Path) -> bool:
    try:
        st = path.stat()
        return st.st_size > 0
    except OSError:
        return False


def _is_thumb_name(name_low: str) -> bool:
    return "_t." in name_low or "thumb" in name_low or name_low.endswith("_t")


_QUALITY_TIER_RANK: dict[str, int] = {
    "thumb": 0,
    "preview": 1,
    "attach": 2,
    "hd": 3,
}


def _strip_variant_stem(stem: str) -> list[str]:
    out: list[str] = []
    for suffix in ("_thumb", "_hd", "_t", "_b", "_h"):
        if stem.endswith(suffix) and len(stem) > len(suffix):
            cand = stem[: -len(suffix)]
            if cand not in out:
                out.append(cand)
    if "." in stem:
        inner = stem.rsplit(".", 1)[0]
        if inner and inner not in out:
            out.append(inner)
        for suffix in ("_thumb", "_hd", "_t", "_b", "_h"):
            if inner.endswith(suffix) and len(inner) > len(suffix):
                cand2 = inner[: -len(suffix)]
                if cand2 not in out:
                    out.append(cand2)
    return out


def _is_wechat_cache_subpath(path: Path, roots: Sequence[Path] = ()) -> bool:
    """Return True if `path` resides under WeChat's `cache/` or `temp/` subdirectory (ignoring OS `/tmp` or `AppData/Local/Temp`)."""
    if roots:
        for r in roots:
            try:
                rel = path.relative_to(r)
            except ValueError:
                continue
            r_name = r.name.lower()
            if r_name in {"cache", "temp"}:
                return True
            rel_dirs = tuple(seg.lower() for seg in rel.parts[:-1])
            if "cache" in rel_dirs or "temp" in rel_dirs:
                return True
        return False

    dir_parts = tuple(seg.lower() for seg in path.parts[:-1])
    if "xwechat_files" in dir_parts:
        idx = dir_parts.index("xwechat_files")
        sub_dirs = dir_parts[idx + 2 :]
        return "cache" in sub_dirs or "temp" in sub_dirs

    # Fallback when called without `roots` outside standard `xwechat_files/<acct>` layout:
    # require explicit WeChat `cache/.../message` structure so OS temp dirs never match!
    for i, seg in enumerate(dir_parts):
        if seg == "cache" and "message" in dir_parts[i + 1 :]:
            return True
    return False


def classify_media_candidate(path: Path, *, roots: Sequence[Path] = ()) -> str:
    """Classify a local WeChat media file into `'thumb'`, `'preview'`, `'attach'`, or `'hd'`."""
    name_low = path.name.lower()
    stem_low = path.stem.lower()
    inner_stem = stem_low.rsplit(".", 1)[0] if "." in stem_low else stem_low
    if (
        _is_thumb_name(name_low)
        or stem_low.endswith(("_t", "_thumb"))
        or inner_stem.endswith(("_t", "_thumb"))
    ):
        return "thumb"

    if (
        "_b." in name_low
        or stem_low.endswith("_b")
        or inner_stem.endswith("_b")
        or _is_wechat_cache_subpath(path, roots)
    ):
        return "preview"

    if (
        "_h." in name_low
        or "_hd." in name_low
        or stem_low.endswith(("_h", "_hd"))
        or inner_stem.endswith(("_h", "_hd"))
    ):
        return "hd"

    return "attach"


def media_candidate_rank(path: Path, *, roots: Sequence[Path] = ()) -> tuple[int, int, int]:
    """Return `(tier_rank, byte_size, mtime_ns)` for non-empty files, or `(-1, 0, 0)` if invalid."""
    if path.suffix.lower() in _SKIP_EXTENSIONS:
        return (-1, 0, 0)
    try:
        st = path.stat()
    except OSError:
        return (-1, 0, 0)
    if st.st_size <= 0:
        return (-1, 0, 0)
    tier = classify_media_candidate(path, roots=roots)
    return (_QUALITY_TIER_RANK.get(tier, 1), int(st.st_size), int(st.st_mtime_ns))


def is_likely_incomplete_stream_write(
    local_size: int,
    declared_size: int,
    *,
    msg_type: str,
) -> bool:
    """Return True when a `>=64 KiB` file/video on disk is still clearly mid-flush (`<95%` of declared bytes)."""
    norm_type = (msg_type or "").strip().lower()
    if norm_type not in {"file", "video"}:
        return False
    decl = int(declared_size or 0)
    loc = int(local_size or 0)
    return decl >= 65_536 and 0 < loc < int(decl * 0.95)


def evaluate_landed_media_quality(
    full_path: Path | None,
    thumb_path: Path | None,
    *,
    msg_type: str,
    media_meta: dict[str, object],
    detected_mime: str = "",
) -> tuple[str, bool, int, int]:
    """Compute `(quality, is_original, declared_size, local_size)` preserving declared & local byte sizes."""
    raw_hd = media_meta.get("hd_size")
    hd_size = int(raw_hd) if isinstance(raw_hd, (int, float)) else 0
    raw_decl = media_meta.get("declared_size")
    if not isinstance(raw_decl, (int, float)) or int(raw_decl) <= 0:
        raw_decl = media_meta.get("size")
    declared_size = int(raw_decl) if isinstance(raw_decl, (int, float)) else 0
    if hd_size > declared_size:
        declared_size = hd_size

    if full_path is None:
        return ("thumb" if thumb_path is not None else "none", False, declared_size, 0)

    try:
        local_size = int(full_path.stat().st_size)
    except OSError:
        return ("thumb" if thumb_path is not None else "none", False, declared_size, 0)

    if local_size <= 0:
        return ("thumb" if thumb_path is not None else "none", False, declared_size, 0)

    is_image = (msg_type or "").strip().lower() == "image"
    is_wxgf = "wxgf" in (detected_mime or "").strip().lower()
    tier = classify_media_candidate(full_path)
    if tier in {"preview", "thumb"}:
        return ("preview", False, declared_size, local_size)
    if tier == "hd":
        if is_image:
            target_orig = hd_size or declared_size
            if is_wxgf:
                if target_orig > 0 and local_size < min(4096, target_orig):
                    return ("attach", False, declared_size, local_size)
            elif target_orig > 0 and local_size < int(target_orig * 0.90):
                return ("attach", False, declared_size, local_size)
        return ("original", True, declared_size, local_size)

    if is_image:
        # WeChat 4.x CDN delivers standard (non-HD) images as HEVC-encoded WXGF whose `.dat` size is
        # legitimately 5-10x smaller than the XML JPEG `length` — never treat it as an unlanded HD image.
        if is_wxgf and hd_size <= 0:
            return ("original", True, declared_size, local_size)
        target_orig = hd_size or declared_size
        if target_orig > 0 and local_size < int(target_orig * 0.90):
            return ("attach", False, declared_size, local_size)

    return ("original", True, declared_size, local_size)


class MediaFileLocator:
    """Indexes watched media subdirectories by filename, stem, and 32-hex MD5 with mtime invalidation."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._dirs: dict[Path, _DirSnapshot] = {}
        self._by_name: dict[str, set[Path]] = {}
        self._by_stem: dict[str, set[Path]] = {}
        self._by_md5: dict[str, set[Path]] = {}
        self._file_names: dict[Path, str] = {}
        self.scan_count: int = 0

    def invalidate(self) -> None:
        """Drop all cached directory snapshots and reverse lookup maps."""
        with self._lock:
            self._dirs.clear()
            self._by_name.clear()
            self._by_stem.clear()
            self._by_md5.clear()
            self._file_names.clear()

    def _index_file(self, path: Path) -> None:
        name_low = path.name.lower()
        self._file_names[path] = name_low
        self._by_name.setdefault(name_low, set()).add(path)

        stem = path.stem.lower()
        self._by_stem.setdefault(stem, set()).add(path)
        for alt_stem in _strip_variant_stem(stem):
            self._by_stem.setdefault(alt_stem, set()).add(path)

        for md5_tok in _HEX32_RE.findall(name_low):
            self._by_md5.setdefault(md5_tok, set()).add(path)

    def _unindex_file(self, path: Path) -> None:
        name_low = self._file_names.pop(path, None)
        if name_low is None:
            return
        for bucket_map, key in (
            (self._by_name, name_low),
            (self._by_stem, path.stem.lower()),
        ):
            s = bucket_map.get(key)
            if s is not None:
                s.discard(path)
                if not s:
                    bucket_map.pop(key, None)

        stem = path.stem.lower()
        for alt_stem in _strip_variant_stem(stem):
            s = self._by_stem.get(alt_stem)
            if s is not None:
                s.discard(path)
                if not s:
                    self._by_stem.pop(alt_stem, None)

        for md5_tok in _HEX32_RE.findall(name_low):
            s = self._by_md5.get(md5_tok)
            if s is not None:
                s.discard(path)
                if not s:
                    self._by_md5.pop(md5_tok, None)

    def _remove_dir_subtree(self, dir_path: Path) -> None:
        snap = self._dirs.pop(dir_path, None)
        if snap is None:
            return
        for fpath in snap.files:
            self._unindex_file(fpath)
        for sub in snap.subdirs:
            self._remove_dir_subtree(sub)

    def _refresh_dir(self, dir_path: Path, *, now_ns: int, force_recent: bool) -> None:
        try:
            st = dir_path.stat()
        except OSError:
            self._remove_dir_subtree(dir_path)
            return

        snap = self._dirs.get(dir_path)
        mtime_ns = st.st_mtime_ns
        need_scan = (
            snap is None
            or snap.mtime_ns != mtime_ns
            or (force_recent and abs(now_ns - mtime_ns) < _RECENT_DIR_WINDOW_NS)
        )

        if need_scan:
            old_files = set(snap.files) if snap is not None else set()
            old_subdirs = set(snap.subdirs) if snap is not None else set()
            new_files: list[Path] = []
            new_subdirs: list[Path] = []

            self.scan_count += 1
            try:
                with os.scandir(dir_path) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                new_subdirs.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                p = Path(entry.path)
                                if p.suffix.lower() not in _SKIP_EXTENSIONS:
                                    new_files.append(p)
                        except OSError:
                            continue
            except OSError:
                self._remove_dir_subtree(dir_path)
                return

            new_files_set = set(new_files)
            new_subdirs_set = set(new_subdirs)

            for removed_file in old_files - new_files_set:
                self._unindex_file(removed_file)
            for added_file in new_files_set - old_files:
                self._index_file(added_file)
            for removed_sub in old_subdirs - new_subdirs_set:
                self._remove_dir_subtree(removed_sub)

            snap = _DirSnapshot(
                mtime_ns=mtime_ns,
                files=tuple(new_files),
                subdirs=tuple(new_subdirs),
            )
            self._dirs[dir_path] = snap

        for sub in snap.subdirs:
            self._refresh_dir(sub, now_ns=now_ns, force_recent=force_recent)

    def refresh(self, roots: list[Path], *, force_recent: bool = False) -> None:
        """Incrementally refresh only subdirectories whose `mtime_ns` changed."""
        now_ns = time.time_ns()
        with self._lock:
            for root in roots:
                if root.is_dir():
                    self._refresh_dir(root, now_ns=now_ns, force_recent=force_recent)

    def _lookup_candidates_in_memory(
        self,
        tokens: list[str],
        roots: list[Path],
    ) -> list[Path]:
        seen: set[Path] = set()
        candidates: list[Path] = []

        def _add_bucket(paths: set[Path] | None) -> None:
            if not paths:
                return
            for p in sorted(paths):
                if p not in seen and any(p.is_relative_to(r) for r in roots):
                    seen.add(p)
                    candidates.append(p)

        # 1. O(1) exact index lookups (MD5, filename, stem)
        for tok in tokens:
            if len(tok) == 32 and _HEX32_RE.fullmatch(tok):
                _add_bucket(self._by_md5.get(tok))
            _add_bucket(self._by_name.get(tok))
            _add_bucket(self._by_stem.get(tok))
            if "." in tok:
                _add_bucket(self._by_stem.get(tok.rsplit(".", 1)[0]))

        # 2. RAM-only substring match against cached filenames (zero disk syscalls)
        if not candidates:
            for path, cname in self._file_names.items():
                if path in seen:
                    continue
                if any(tok in cname for tok in tokens) and any(path.is_relative_to(r) for r in roots):
                    seen.add(path)
                    candidates.append(path)

        return candidates

    def locate(
        self,
        roots: list[Path],
        search_tokens: list[str],
        *,
        full_path: Path | None = None,
        thumb_path: Path | None = None,
        force_refresh: bool = False,
    ) -> tuple[Path | None, Path | None]:
        """Locate highest-quality `(full_path, thumb_path)` matching `search_tokens` under `roots`."""
        valid_roots = [r for r in roots if r.is_dir()]
        if not valid_roots or not search_tokens:
            return full_path, thumb_path

        def _pick(cands: list[Path], cur_full: Path | None, cur_thumb: Path | None) -> tuple[Path | None, Path | None]:
            best_full: Path | None = cur_full if (cur_full is not None and _is_nonempty_file(cur_full)) else None
            best_full_rank = media_candidate_rank(best_full, roots=valid_roots) if best_full is not None else (-1, 0, 0)
            best_thumb: Path | None = cur_thumb if (cur_thumb is not None and _is_nonempty_file(cur_thumb)) else None
            best_thumb_size = best_thumb.stat().st_size if best_thumb is not None else 0

            for cand in cands:
                rank = media_candidate_rank(cand, roots=valid_roots)
                if rank[0] < 0:
                    continue
                if rank[0] == 0:  # thumb
                    if best_thumb is None or rank[1] > best_thumb_size:
                        best_thumb = cand
                        best_thumb_size = rank[1]
                else:
                    if best_full is None or rank > best_full_rank:
                        best_full = cand
                        best_full_rank = rank
            return best_full, best_thumb

        with self._lock:
            # Ensure roots have been indexed at least once
            unindexed = [r for r in valid_roots if r not in self._dirs]
            if unindexed:
                self.refresh(unindexed, force_recent=False)

            if not force_refresh:
                cands = self._lookup_candidates_in_memory(search_tokens, valid_roots)
                full_path, thumb_path = _pick(cands, full_path, thumb_path)
                if (
                    full_path is not None
                    and thumb_path is not None
                    and classify_media_candidate(full_path, roots=valid_roots) in {"attach", "hd"}
                ):
                    return full_path, thumb_path

            # Incremental mtime-based refresh when forced, missing full/thumb, or only cache preview exists
            self.refresh(valid_roots, force_recent=True)
            cands = self._lookup_candidates_in_memory(search_tokens, valid_roots)
            return _pick(cands, full_path, thumb_path)

    def locate_by_md5s(self, roots: list[Path], md5s: list[str]) -> list[Path]:
        """Return all indexed non-empty files matching any MD5 token under `roots`."""
        valid_roots = [r for r in roots if r.is_dir()]
        clean_md5s = [m.strip().lower() for m in md5s if m and m.strip()]
        if not valid_roots or not clean_md5s:
            return []

        with self._lock:
            unindexed = [r for r in valid_roots if r not in self._dirs]
            if unindexed:
                self.refresh(unindexed, force_recent=False)

            cands = [p for p in self._lookup_candidates_in_memory(clean_md5s, valid_roots) if _is_nonempty_file(p)]
            if cands:
                return cands

            self.refresh(valid_roots, force_recent=True)
            return [p for p in self._lookup_candidates_in_memory(clean_md5s, valid_roots) if _is_nonempty_file(p)]
