"""Incremental mtime-indexed media file locator replacing recursive `rglob('*')` scans."""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

_SKIP_EXTENSIONS = frozenset({".db", ".db-wal", ".db-shm", ".sqlite", ".json"})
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
        if stem.endswith("_t") and len(stem) > 2:
            self._by_stem.setdefault(stem[:-2], set()).add(path)
        elif stem.endswith("_thumb") and len(stem) > 6:
            self._by_stem.setdefault(stem[:-6], set()).add(path)
        # Handle double extensions like `<md5>.jpg.dat`
        if "." in stem:
            inner_stem = stem.rsplit(".", 1)[0]
            if inner_stem:
                self._by_stem.setdefault(inner_stem, set()).add(path)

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
        for alt_stem in (
            stem[:-2] if stem.endswith("_t") and len(stem) > 2 else "",
            stem[:-6] if stem.endswith("_thumb") and len(stem) > 6 else "",
            stem.rsplit(".", 1)[0] if "." in stem else "",
        ):
            if alt_stem:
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
    ) -> tuple[Path | None, Path | None]:
        """Locate `(full_path, thumb_path)` matching `search_tokens` under `roots`."""
        valid_roots = [r for r in roots if r.is_dir()]
        if not valid_roots or not search_tokens:
            return full_path, thumb_path

        def _pick(cands: list[Path], cur_full: Path | None, cur_thumb: Path | None) -> tuple[Path | None, Path | None]:
            for cand in cands:
                if not _is_nonempty_file(cand):
                    continue
                if _is_thumb_name(cand.name.lower()):
                    cur_thumb = cur_thumb or cand
                else:
                    cur_full = cur_full or cand
                if cur_full is not None and cur_thumb is not None:
                    break
            return cur_full, cur_thumb

        with self._lock:
            # Ensure roots have been indexed at least once
            unindexed = [r for r in valid_roots if r not in self._dirs]
            if unindexed:
                self.refresh(unindexed, force_recent=False)

            cands = self._lookup_candidates_in_memory(search_tokens, valid_roots)
            full_path, thumb_path = _pick(cands, full_path, thumb_path)
            if full_path is not None and thumb_path is not None:
                return full_path, thumb_path

            # Incremental mtime-based refresh only when still missing full or thumb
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
