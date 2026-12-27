#!/usr/bin/env python3
"""Phase 0 diagnostic tool for official Linux WeChat 4.x inside wechat-box.

Provides three read-only diagnostic checks:
1. Process purity audit (/proc/<pid>/maps and /proc/<pid>/environ) ensuring
   ZERO LD_PRELOAD, ZERO LD_AUDIT, and ZERO injected shared libraries.
2. Live AT-SPI2 accessibility control tree dump (text or JSON) for WeChat 4.x.
3. Read-only dry-run SQLCipher 4 key extraction & Page 1 HMAC verification via
   `wechat_box.key_extractor`.

All parsing and formatting helpers are pure Python so unit tests run on any OS.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

FORBIDDEN_ENV_KEYS = frozenset({"LD_PRELOAD", "LD_AUDIT"})
FORBIDDEN_ENV_PREFIXES = ("PROXYCHAINS_", "FRIDA_")

FORBIDDEN_LIB_PATTERNS = (
    re.compile(r"libproxychains", re.IGNORECASE),
    re.compile(r"frida[-_]?(agent|gadget|core)", re.IGNORECASE),
    re.compile(r"libpreload", re.IGNORECASE),
    re.compile(r"wx[-_]?hook", re.IGNORECASE),
    re.compile(r"injector\.so", re.IGNORECASE),
)


@dataclass(slots=True)
class PurityReport:
    """Result of auditing /proc/<pid>/maps and /proc/<pid>/environ."""

    is_pure: bool
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    loaded_libs_count: int = 0
    env_var_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_proc_environ(environ_bytes: bytes) -> dict[str, str]:
    """Parse NUL-delimited /proc/<pid>/environ bytes into a dict."""
    env: dict[str, str] = {}
    if not environ_bytes:
        return env
    for entry in environ_bytes.split(b"\x00"):
        if not entry:
            continue
        decoded = entry.decode("utf-8", errors="replace")
        if "=" in decoded:
            key, val = decoded.split("=", 1)
            env[key] = val
    return env


def check_proc_purity(maps_text: str, environ_bytes: bytes) -> PurityReport:
    """Verify a process has zero LD_PRELOAD and zero injected shared libraries."""
    violations: list[str] = []
    warnings: list[str] = []

    env = parse_proc_environ(environ_bytes)
    for key in sorted(FORBIDDEN_ENV_KEYS):
        val = env.get(key, "").strip()
        if val:
            violations.append(f"forbidden environment variable set: {key}={val}")

    for key, val in sorted(env.items()):
        if any(key.startswith(prefix) for prefix in FORBIDDEN_ENV_PREFIXES) and val.strip():
            violations.append(f"forbidden injector environment variable set: {key}={val}")

    loaded_libs: set[str] = set()
    for raw_line in maps_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 5)
        perms = parts[1] if len(parts) > 1 else ""
        pathname = parts[5].strip() if len(parts) > 5 else ""

        if pathname and not pathname.startswith("["):
            if ".so" in pathname:
                loaded_libs.add(pathname)
            for pattern in FORBIDDEN_LIB_PATTERNS:
                if pattern.search(pathname):
                    violations.append(f"forbidden mapped library detected: {pathname}")
                    break
            if "(deleted)" in pathname and ".so" in pathname:
                warnings.append(f"deleted shared library mapping present: {pathname}")

        if perms == "rwxp" and not pathname:
            warnings.append(f"anonymous rwxp region present (possible JIT): {parts[0]}")

    return PurityReport(
        is_pure=len(violations) == 0,
        violations=sorted(set(violations)),
        warnings=warnings,
        loaded_libs_count=len(loaded_libs),
        env_var_count=len(env),
    )


def read_proc_purity(pid: int, proc_root: str | Path = "/proc") -> PurityReport:
    """Read /proc/<pid>/maps and /proc/<pid>/environ and run purity checks."""
    base = Path(proc_root) / str(pid)
    maps_text = (base / "maps").read_text(encoding="utf-8", errors="replace")
    environ_bytes = (base / "environ").read_bytes()
    return check_proc_purity(maps_text, environ_bytes)


def find_wechat_pid(proc_root: str | Path = "/proc", target_comm: str = "wechat") -> int | None:
    """Locate a running WeChat PID by scanning /proc/<pid>/comm (read-only)."""
    root = Path(proc_root)
    if not root.exists():
        return None
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.name.isdigit():
            continue
        comm_path = entry / "comm"
        try:
            comm = comm_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if comm.lower() == target_comm.lower():
            return int(entry.name)
    return None


def format_atspi_tree(node: dict[str, Any], indent: int = 0, max_depth: int = 12) -> str:
    """Format an AT-SPI2 node dictionary into readable indented text."""
    lines: list[str] = []

    def _walk(cur: dict[str, Any], depth: int) -> None:
        prefix = "  " * depth
        role = str(cur.get("role", "unknown"))
        name = str(cur.get("name", ""))
        states = cur.get("states") or []
        extents = cur.get("extents")

        parts = [f"{prefix}[{role}]"]
        if name:
            parts.append(f"{name!r}")
        if states:
            parts.append(f"states=({','.join(str(s) for s in states)})")
        if isinstance(extents, dict) and {"x", "y", "width", "height"} <= set(extents):
            parts.append(
                f"rect=({extents['x']},{extents['y']},{extents['width']}x{extents['height']})"
            )
        lines.append(" ".join(parts))

        children = cur.get("children") or []
        if depth >= max_depth:
            if children:
                lines.append(f"{'  ' * (depth + 1)}... ({len(children)} children truncated)")
            return
        for child in children:
            if isinstance(child, dict):
                _walk(child, depth + 1)

    _walk(node, indent)
    return "\n".join(lines)


def _accessible_to_dict(acc: Any, depth: int, max_depth: int) -> dict[str, Any]:
    """Convert a live gi.repository.Atspi.Accessible node to a plain dict."""
    try:
        role = acc.get_role_name() or "unknown"
    except Exception:
        role = "unknown"
    try:
        name = acc.get_name() or ""
    except Exception:
        name = ""

    states: list[str] = []
    try:
        state_set = acc.get_state_set()
        if state_set is not None:
            states = [str(s.value_nick) for s in state_set.get_states()]
    except Exception:
        pass

    extents: dict[str, int] | None = None
    try:
        comp = acc.get_component_iface()
        if comp is not None:
            rect = comp.get_extents(0)
            extents = {"x": rect.x, "y": rect.y, "width": rect.width, "height": rect.height}
    except Exception:
        pass

    children: list[dict[str, Any]] = []
    if depth < max_depth:
        try:
            count = acc.get_child_count()
        except Exception:
            count = 0
        for idx in range(max(0, count)):
            try:
                child = acc.get_child_at_index(idx)
            except Exception:
                continue
            if child is not None:
                children.append(_accessible_to_dict(child, depth + 1, max_depth))

    node: dict[str, Any] = {"role": role, "name": name, "states": states, "children": children}
    if extents is not None:
        node["extents"] = extents
    return node


def dump_atspi_tree_live(app_name: str = "wechat", max_depth: int = 12) -> dict[str, Any]:
    """Inspect the live AT-SPI2 desktop and return the matching application tree."""
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi  # type: ignore[import-not-found]
    except Exception as exc:
        raise RuntimeError(
            "AT-SPI2 Python bindings (PyGObject / gir1.2-atspi-2.0) are unavailable in this environment"
        ) from exc

    desktop = Atspi.get_desktop(0)
    if desktop is None:
        raise RuntimeError("AT-SPI2 desktop(0) returned None; verify DISPLAY and AT-SPI bus")

    target = app_name.lower()
    for idx in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(idx)
        if app is None:
            continue
        name = (app.get_name() or "").lower()
        if target in name:
            return _accessible_to_dict(app, 0, max_depth)

    raise LookupError(f"Application matching {app_name!r} not found in AT-SPI2 desktop")


def verify_key_extraction_dry_run(pid: int, db_dir: str | Path) -> dict[str, Any]:
    """Invoke wechat_box.key_extractor in read-only dry-run mode to verify Page 1 HMAC."""
    db_path = Path(db_dir)
    if not db_path.exists():
        return {"ok": False, "error": f"db_dir does not exist: {db_path}", "verified_dbs": []}

    try:
        from wechat_box import key_extractor  # type: ignore[import-not-found]
    except Exception as exc:
        return {
            "ok": False,
            "error": f"wechat_box.key_extractor unavailable: {exc}",
            "verified_dbs": [],
        }

    # Support either extract_keys_for_dir / extract_all_keys / KeyExtractor APIs cleanly.
    if hasattr(key_extractor, "extract_keys_for_dir"):
        result = key_extractor.extract_keys_for_dir(pid, str(db_path), persist=False)
        verified = sorted(result.keys()) if isinstance(result, dict) else []
        return {"ok": bool(verified), "verified_dbs": verified, "count": len(verified)}

    if hasattr(key_extractor, "extract_all_keys"):
        result = key_extractor.extract_all_keys(pid=pid, db_dir=str(db_path))
        verified = sorted(result.keys()) if isinstance(result, dict) else []
        return {"ok": bool(verified), "verified_dbs": verified, "count": len(verified)}

    if hasattr(key_extractor, "KeyExtractor"):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="wx_key_dryrun_") as tmp_dir:
            extractor = key_extractor.KeyExtractor(
                db_storage_dir=db_path,
                keys_cache_path=Path(tmp_dir) / "db_keys.json",
            )
            if hasattr(extractor, "extract_for_pid"):
                result = extractor.extract_for_pid(pid)
                verified = sorted(result.keys()) if isinstance(result, dict) else []
                return {"ok": bool(verified), "verified_dbs": verified, "count": len(verified)}
            if hasattr(extractor, "extract_all"):
                result = extractor.extract_all(pid, db_path)
                verified = sorted(result.keys()) if isinstance(result, dict) else []
                return {"ok": bool(verified), "verified_dbs": verified, "count": len(verified)}

    return {
        "ok": False,
        "error": "No supported dry-run extraction entrypoint found on wechat_box.key_extractor",
        "verified_dbs": [],
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inspect_atspi.py",
        description="Phase 0 diagnostic tool for WeChat 4.x process purity, AT-SPI2 tree, and SQLCipher 4 dry-run.",
    )
    parser.add_argument("--pid", type=int, default=None, help="Target WeChat PID (auto-detected if omitted)")
    parser.add_argument("--proc-root", default="/proc", help="Custom /proc root path (useful for testing)")
    parser.add_argument("--app-name", default="wechat", help="AT-SPI2 application name substring (default: wechat)")
    parser.add_argument("--check-purity", action="store_true", help="Audit /proc/<pid>/maps and /proc/<pid>/environ")
    parser.add_argument("--dump-atspi", action="store_true", help="Dump live AT-SPI2 accessibility control tree")
    parser.add_argument(
        "--atspi-format",
        choices=("text", "json"),
        default="text",
        help="Output format for AT-SPI2 tree dump",
    )
    parser.add_argument("--max-depth", type=int, default=12, help="Maximum AT-SPI2 tree traversal depth")
    parser.add_argument(
        "--verify-keys",
        action="store_true",
        help="Run read-only SQLCipher 4 key extraction dry-run & Page 1 HMAC check",
    )
    parser.add_argument(
        "--db-dir",
        default=os.environ.get("WECHAT_DB_DIR", "/var/lib/wechat/xwechat_files"),
        help="Directory containing WeChat SQLCipher 4 .db files for --verify-keys",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if not (args.check_purity or args.dump_atspi or args.verify_keys):
        args.check_purity = True
        args.dump_atspi = True

    pid = args.pid
    if pid is None and (args.check_purity or args.verify_keys):
        pid = find_wechat_pid(args.proc_root, target_comm=args.app_name)
        if pid is None:
            print(f"[ERROR] Could not auto-detect running {args.app_name!r} PID under {args.proc_root}", file=sys.stderr)
            return 2

    exit_code = 0

    if args.check_purity:
        assert pid is not None
        try:
            report = read_proc_purity(pid, proc_root=args.proc_root)
        except OSError as exc:
            print(f"[ERROR] Failed to inspect /proc/{pid}: {exc}", file=sys.stderr)
            return 2

        status = "PURE" if report.is_pure else "VIOLATION"
        print(
            f"[PURITY] pid={pid} status={status} libs={report.loaded_libs_count} "
            f"env_vars={report.env_var_count} warnings={len(report.warnings)}"
        )
        for violation in report.violations:
            print(f"  [FAIL] {violation}", file=sys.stderr)
        for warning in report.warnings:
            print(f"  [WARN] {warning}")
        if not report.is_pure:
            exit_code = 1

    if args.dump_atspi:
        try:
            tree = dump_atspi_tree_live(app_name=args.app_name, max_depth=args.max_depth)
        except Exception as exc:
            print(f"[ERROR] AT-SPI2 dump failed: {exc}", file=sys.stderr)
            exit_code = exit_code or 1
        else:
            if args.atspi_format == "json":
                print(json.dumps(tree, ensure_ascii=False, indent=2))
            else:
                print(format_atspi_tree(tree, max_depth=args.max_depth))

    if args.verify_keys:
        assert pid is not None
        res = verify_key_extraction_dry_run(pid=pid, db_dir=args.db_dir)
        print(f"[KEYS] {json.dumps(res, ensure_ascii=False)}")
        if not res.get("ok"):
            exit_code = exit_code or 1

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
