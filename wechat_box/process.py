"""Zero-injection WeChat 4.x process supervisor and optional NIC-level tun2socks manager.

Anti-goal invariants strictly enforced:
- NEVER inject LD_PRELOAD, LD_AUDIT, proxychains4, Frida, or GDB into WeChat.
- Optional WECHAT_PROXY (socks5://...) is handled strictly at the container NIC/routing
  layer via hev-socks5-tunnel (tun2socks), leaving WeChat's ELF/process space 100% pure.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

logger = logging.getLogger(__name__)

# Dynamic libraries loaded via dlopen() stubs or runtime plugins by unmodified WeChat 4.x
# (e.g., Qt6 `wayland;xcb` Wayland client/EGL/cursor stubs, GLVND, PulseAudio, XScreenSaver,
# Vulkan OCR/WMPF, XCB cursor, and WeChatAppEx XComposite/XDamage). Missing Wayland stub
# libraries cause `InitializeWaylandStubs` to fail and immediately `abort()` (SIGABRT / -6).
WECHAT_REQUIRED_DLOPEN_SONAMES: tuple[str, ...] = (
    "libwayland-client.so.0",
    "libwayland-egl.so.1",
    "libwayland-cursor.so.0",
    "libGLdispatch.so.0",
    "libEGL.so.1",
    "libGL.so.1",
    "libpulse.so.0",
    "libXss.so.1",
    "libvulkan.so.1",
    "libxcb-cursor.so.0",
    "libXcomposite.so.1",
    "libXdamage.so.1",
)


def verify_wechat_runtime_deps(
    wechat_dir: str | Path = "/opt/wechat",
    *,
    dlopen_fn: Callable[[str], Any] | None = None,
    ldd_runner: Callable[[Path], tuple[int, str]] | None = None,
) -> None:
    """Verify WeChat 4.x dynamic-linker (`DT_NEEDED`) and `dlopen`-stub shared libraries exist.

    Used by `Dockerfile.wechat` build-time self-checks on amd64 and arm64 so missing runtime
    libraries fail the image build instead of causing a runtime `SIGABRT` (-6) crash loop.
    Never modifies any file under `wechat_dir`.
    """
    import ctypes
    import subprocess

    loader = ctypes.CDLL if dlopen_fn is None else dlopen_fn
    missing_dlopen: list[str] = []
    for soname in WECHAT_REQUIRED_DLOPEN_SONAMES:
        try:
            loader(soname)
        except OSError as exc:
            missing_dlopen.append(f"{soname} ({exc})")

    root = Path(wechat_dir)
    if ldd_runner is None:

        def _run_ldd(elf_path: Path) -> tuple[int, str]:
            res = subprocess.run(
                ["ldd", str(elf_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            out = res.stdout or ""
            if res.stderr:
                out = f"{out}\n{res.stderr}" if out else res.stderr
            return res.returncode, out

        runner = _run_ldd
    else:
        runner = ldd_runner

    missing_ldd: list[str] = []
    for rel in ("wechat", "RadiumWMPF/runtime/WeChatAppEx"):
        candidate = root / rel
        bin_candidate = candidate.with_name(f"{candidate.name}.bin")
        if bin_candidate.is_file():
            candidate = bin_candidate
        if not candidate.is_file():
            continue
        rc, out = runner(candidate)
        not_found = [line.strip() for line in out.splitlines() if "not found" in line.lower()]
        if rc != 0 or not_found:
            detail = ", ".join(not_found) if not_found else f"ldd exited with {rc}"
            missing_ldd.append(f"{candidate.name}: {detail}")

    if missing_dlopen or missing_ldd:
        parts: list[str] = []
        if missing_dlopen:
            parts.append("dlopen stubs missing: " + "; ".join(missing_dlopen))
        if missing_ldd:
            parts.append("ELF DT_NEEDED missing: " + "; ".join(missing_ldd))
        raise RuntimeError("WeChat runtime dependency check failed — " + " | ".join(parts))

# Environment variables that MUST NEVER leak into the WeChat process.
FORBIDDEN_ENV_EXACT: frozenset[str] = frozenset(
    {
        "LD_PRELOAD",
        "LD_AUDIT",
        "LD_DEBUG",
        "LD_DEBUG_OUTPUT",
        "LD_PROFILE",
        "LD_ORIGIN_PATH",
        "LD_SHOW_AUXV",
        "LD_DYNAMIC_WEAK",
        "LD_BIND_NOW",
        "WECHAT_PROXY",
    }
)

FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = (
    "PROXYCHAINS",
    "TSOCKS",
    "TORSOCKS",
)

FORBIDDEN_ENV_SUFFIXES: tuple[str, ...] = ("_PROXY",)

DEFAULT_BYPASS_CIDRS: tuple[str, ...] = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "127.0.0.0/8",
)

DEFAULT_PULSE_SINK = "wx_spk"
DEFAULT_PULSE_SOURCE = "wx_mic"
DEFAULT_PULSE_OUT_SINK = "wx_out"
DEFAULT_TUN_IPV4 = "100.115.92.1"
_MACHINE_ID_HEX_RE = re.compile(r"^[0-9a-f]{32}$")


def ensure_persistent_machine_id(
    wechat_home: str | Path,
    *,
    etc_machine_id: Path = Path("/etc/machine-id"),
    dbus_machine_id: Path = Path("/var/lib/dbus/machine-id"),
) -> str:
    """Persist a unique per-instance 32-hex `machine-id` under `wechat_home/.wxbridge/machine-id`
    and sync it to `/etc/machine-id` and `/var/lib/dbus/machine-id` when writable.
    """
    home_path = Path(wechat_home)
    state_dir = home_path / ".wxbridge"
    state_dir.mkdir(parents=True, exist_ok=True)
    mid_file = state_dir / "machine-id"

    machine_id = ""
    if mid_file.is_file():
        with contextlib.suppress(OSError):
            cand = mid_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
            if _MACHINE_ID_HEX_RE.fullmatch(cand):
                machine_id = cand

    if not machine_id:
        machine_id = secrets.token_hex(16)
        tmp_path = state_dir / f".machine-id.tmp.{os.getpid()}"
        with contextlib.suppress(OSError):
            tmp_path.write_text(f"{machine_id}\n", encoding="utf-8")
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, mid_file)

    for target in (etc_machine_id, dbus_machine_id):
        with contextlib.suppress(OSError):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"{machine_id}\n", encoding="utf-8")
    return machine_id


def build_pulseaudio_setup_commands(
    *,
    sink_name: str = DEFAULT_PULSE_SINK,
    source_name: str = DEFAULT_PULSE_SOURCE,
    output_sink_name: str = DEFAULT_PULSE_OUT_SINK,
) -> list[list[str]]:
    """Build user-space pactl commands for isolated virtual mic and silent playback sink.

    - `<sink_name>` (`wx_spk`) feeds `<source_name>` (`wx_mic`) via `module-remap-source`
      so Qt/WeChat 4.1.13+ sees a real non-monitor microphone (`device.class != monitor`)
      for hold-to-talk native voice notes.
    - `<output_sink_name>` (`wx_out`) receives WeChat's `PULSE_SINK` playback so WeChat
      notification chimes never loop back into `<source_name>`.
    """
    cmds: list[list[str]] = [
        [
            "pactl",
            "load-module",
            "module-null-sink",
            f"sink_name={sink_name}",
            "format=s16le",
            "rate=48000",
            "channels=1",
            "sink_properties=device.description=Built-in_Audio_Loopback",
        ],
        [
            "pactl",
            "load-module",
            "module-remap-source",
            f"master={sink_name}.monitor",
            f"source_name={source_name}",
            "rate=48000",
            "channels=1",
            "remix=no",
            "source_properties=device.description=Built-in_Audio_Analog_Mono",
        ],
    ]
    effective_out_sink = (output_sink_name or "").strip() or sink_name
    if effective_out_sink != sink_name:
        cmds.append(
            [
                "pactl",
                "load-module",
                "module-null-sink",
                f"sink_name={effective_out_sink}",
                "format=s16le",
                "rate=48000",
                "channels=1",
                "sink_properties=device.description=Built-in_Audio_Analog_Stereo",
            ]
        )
    cmds.append(["pactl", "set-default-sink", effective_out_sink])
    cmds.append(["pactl", "set-default-source", source_name])
    return cmds


def _is_forbidden_wechat_env_key(key: str) -> bool:
    upper = key.upper()
    if upper in FORBIDDEN_ENV_EXACT:
        return True
    if any(upper.startswith(prefix) for prefix in FORBIDDEN_ENV_PREFIXES):
        return True
    if any(upper.endswith(suffix) for suffix in FORBIDDEN_ENV_SUFFIXES):
        return True
    return False


def sanitize_wechat_env(
    base_env: Mapping[str, str] | None = None,
    *,
    display: str = ":1",
    wechat_home: str | Path = "/var/lib/wechat",
    dbus_address: str | None = None,
    pulse_source: str | None = None,
    pulse_sink: str | None = None,
    pulse_server: str | None = None,
    xdg_runtime_dir: str | None = None,
) -> dict[str, str]:
    """Return a clean environment dict for spawning unmodified /opt/wechat/wechat.

    Explicitly scrubs LD_PRELOAD, LD_AUDIT, proxychains, and *_proxy variables, and
    enables Qt/AT-SPI2 accessibility flags natively.
    """
    source = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {k: v for k, v in source.items() if not _is_forbidden_wechat_env_key(k)}

    home_str = str(wechat_home)
    cleaned["HOME"] = home_str
    cleaned["XDG_CONFIG_HOME"] = f"{home_str.rstrip('/')}/.config"
    cleaned["XDG_DATA_HOME"] = f"{home_str.rstrip('/')}/.local/share"
    cleaned["DISPLAY"] = display
    cleaned["NO_AT_BRIDGE"] = "0"
    cleaned["GTK_MODULES"] = "gail:atk-bridge"
    cleaned["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] = "1"
    cleaned["QT_ACCESSIBILITY"] = "1"
    cleaned["ACCESSIBILITY_ENABLED"] = "1"
    cleaned.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")
    cleaned.pop("ELECTRON_DISABLE_SANDBOX", None)
    cleaned.setdefault("LP_NUM_THREADS", "2")

    if dbus_address:
        cleaned["DBUS_SESSION_BUS_ADDRESS"] = dbus_address
    if xdg_runtime_dir:
        cleaned["XDG_RUNTIME_DIR"] = xdg_runtime_dir
    if pulse_server:
        cleaned["PULSE_SERVER"] = pulse_server
    if pulse_source:
        cleaned["PULSE_SOURCE"] = pulse_source
    if pulse_sink:
        cleaned["PULSE_SINK"] = pulse_sink

    verify_clean_wechat_env(cleaned)
    return cleaned


def verify_clean_wechat_env(env: Mapping[str, str]) -> None:
    """Assert that no injection or proxy-hijack variables exist in WeChat's child env."""
    violations = sorted(k for k in env if _is_forbidden_wechat_env_key(k))
    if violations:
        raise RuntimeError(f"Refusing to launch WeChat with forbidden environment variables: {', '.join(violations)}")


@dataclass(frozen=True)
class ProxyConfig:
    """Parsed SOCKS5 proxy configuration for NIC-level tun2socks."""

    scheme: str
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    @property
    def redaction_safe_uri(self) -> str:
        auth = "***@" if self.username else ""
        return f"{self.scheme}://{auth}{self.host}:{self.port}"


def parse_proxy_url(proxy_url: str) -> ProxyConfig:
    """Parse and validate a SOCKS5 WECHAT_PROXY URL."""
    raw = proxy_url.strip()
    if not raw:
        raise ValueError("Proxy URL must not be empty")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in {"socks5", "socks5h"}:
        raise ValueError(f"Unsupported WECHAT_PROXY scheme {scheme!r}; only socks5:// or socks5h:// is supported")
    if not parsed.hostname:
        raise ValueError(f"Missing host in WECHAT_PROXY: {proxy_url!r}")
    if parsed.port is None or not (1 <= parsed.port <= 65535):
        raise ValueError(f"Missing or invalid port in WECHAT_PROXY: {proxy_url!r}")
    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else None
    return ProxyConfig(
        scheme=scheme,
        host=parsed.hostname,
        port=parsed.port,
        username=username,
        password=password,
    )


def _yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "''")
    return f"'{escaped}'"


def generate_tun2socks_config(
    proxy: ProxyConfig,
    *,
    resolved_address: str | None = None,
    tun_name: str = "tun0",
    mtu: int = 8500,
    tun_ipv4: str = DEFAULT_TUN_IPV4,
    udp_mode: str = "udp",
    log_level: str = "warn",
) -> str:
    """Generate hev-socks5-tunnel YAML configuration."""
    address = resolved_address or proxy.host
    lines = [
        "tunnel:",
        f"  name: {tun_name}",
        f"  mtu: {mtu}",
        f"  ipv4: {tun_ipv4}",
        "socks5:",
        f"  port: {proxy.port}",
        f"  address: {_yaml_quote(address)}",
        f"  udp: {_yaml_quote(udp_mode)}",
    ]
    if proxy.username is not None:
        lines.append(f"  username: {_yaml_quote(proxy.username)}")
    if proxy.password is not None:
        lines.append(f"  password: {_yaml_quote(proxy.password)}")
    lines.extend(
        [
            "misc:",
            "  task-stack-size: 20480",
            "  connect-timeout: 5000",
            "  read-write-timeout: 60000",
            "  log-file: stderr",
            f"  log-level: {log_level}",
        ]
    )
    return "\n".join(lines) + "\n"


def build_tun_route_commands(
    proxy_ip: str,
    default_gw: str,
    default_dev: str,
    *,
    tun_name: str = "tun0",
    tun_ipv4: str = DEFAULT_TUN_IPV4,
    bypass_cidrs: Sequence[str] = DEFAULT_BYPASS_CIDRS,
) -> list[list[str]]:
    """Build iproute2 commands to route container egress through tun0 without routing loops."""
    # Validate IP addresses/CIDRs early so shell/netlink commands cannot be malformed.
    ipaddress.ip_address(proxy_ip)
    ipaddress.ip_address(default_gw)
    ipaddress.ip_address(tun_ipv4)

    commands: list[list[str]] = [
        ["ip", "tuntap", "add", "mode", "tun", "dev", tun_name],
        ["ip", "addr", "replace", f"{tun_ipv4}/30", "dev", tun_name],
        ["ip", "link", "set", "dev", tun_name, "up"],
        ["ip", "route", "replace", f"{proxy_ip}/32", "via", default_gw, "dev", default_dev],
    ]

    for cidr in bypass_cidrs:
        cidr_clean = cidr.strip()
        if not cidr_clean:
            continue
        net = ipaddress.ip_network(cidr_clean, strict=False)
        if net.is_loopback:
            continue
        commands.append(["ip", "route", "replace", str(net), "via", default_gw, "dev", default_dev])

    # Split-default routes override default egress via tun0 while preserving the original default route.
    commands.append(["ip", "route", "replace", "0.0.0.0/1", "dev", tun_name])
    commands.append(["ip", "route", "replace", "128.0.0.0/1", "dev", tun_name])
    return commands


def build_tun_teardown_commands(
    proxy_ip: str,
    *,
    tun_name: str = "tun0",
) -> list[list[str]]:
    """Build iproute2 cleanup commands when stopping tun2socks."""
    ipaddress.ip_address(proxy_ip)
    return [
        ["ip", "route", "del", "0.0.0.0/1", "dev", tun_name],
        ["ip", "route", "del", "128.0.0.0/1", "dev", tun_name],
        ["ip", "route", "del", f"{proxy_ip}/32"],
        ["ip", "link", "del", "dev", tun_name],
    ]


def build_tun_ipv6_guard_commands() -> tuple[list[list[str]], list[str], list[str]]:
    """Build best-effort commands to block direct IPv6 egress bypassing IPv4 `tun0`."""
    sysctl_cmds = [
        ["sysctl", "-w", "net.ipv6.conf.all.disable_ipv6=1"],
        ["sysctl", "-w", "net.ipv6.conf.default.disable_ipv6=1"],
    ]
    fallback_route = ["ip", "-6", "route", "replace", "unreachable", "default", "metric", "100"]
    teardown_route = ["ip", "-6", "route", "del", "unreachable", "default", "metric", "100"]
    return sysctl_cmds, fallback_route, teardown_route


class Tun2SocksManager:
    """Manages hev-socks5-tunnel YAML config, Linux routes, and tunnel daemon process."""

    def __init__(
        self,
        proxy_url: str,
        *,
        config_path: Path = Path("/tmp/hev-socks5-tunnel.yaml"),
        tun_name: str = "tun0",
        tun_ipv4: str = DEFAULT_TUN_IPV4,
        bypass_cidrs: Sequence[str] = DEFAULT_BYPASS_CIDRS,
        binary: str = "hev-socks5-tunnel",
    ) -> None:
        self.proxy = parse_proxy_url(proxy_url)
        self.config_path = Path(config_path)
        self.tun_name = tun_name
        self.tun_ipv4 = tun_ipv4
        self.bypass_cidrs = tuple(bypass_cidrs)
        self.binary = binary
        self.resolved_ip: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._ipv6_route_installed = False

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def resolve_proxy_ip(self) -> str:
        try:
            ipaddress.ip_address(self.proxy.host)
            self.resolved_ip = self.proxy.host
        except ValueError:
            infos = socket.getaddrinfo(self.proxy.host, self.proxy.port, socket.AF_INET, socket.SOCK_STREAM)
            if not infos:
                raise RuntimeError(f"Failed to resolve proxy host {self.proxy.host!r}") from None
            self.resolved_ip = str(infos[0][4][0])
        return self.resolved_ip

    async def resolve_proxy_ip_async(self) -> str:
        try:
            ipaddress.ip_address(self.proxy.host)
            self.resolved_ip = self.proxy.host
        except ValueError:
            loop = asyncio.get_running_loop()
            infos = await loop.getaddrinfo(
                self.proxy.host,
                self.proxy.port,
                family=socket.AF_INET,
                type=socket.SOCK_STREAM,
            )
            if not infos:
                raise RuntimeError(f"Failed to resolve proxy host {self.proxy.host!r}") from None
            self.resolved_ip = str(infos[0][4][0])
        return self.resolved_ip

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode(errors="replace").strip()
                if line:
                    logger.warning("tun2socks: %s", line)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("tun2socks stderr drain stopped", exc_info=True)

    def write_config(self, resolved_ip: str | None = None) -> Path:
        ip_str = resolved_ip or self.resolved_ip or self.proxy.host
        yaml_text = generate_tun2socks_config(
            self.proxy,
            resolved_address=ip_str,
            tun_name=self.tun_name,
            tun_ipv4=self.tun_ipv4,
        )
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(yaml_text, encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(self.config_path, 0o600)
        return self.config_path

    async def _detect_default_route(self) -> tuple[str, str]:
        proc = await asyncio.create_subprocess_exec(
            "ip",
            "-4",
            "route",
            "show",
            "default",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to inspect default route: {stderr.decode(errors='replace').strip()}")
        for line in stdout.decode(errors="replace").splitlines():
            parts = line.split()
            if "via" in parts and "dev" in parts:
                gw = parts[parts.index("via") + 1]
                dev = parts[parts.index("dev") + 1]
                return gw, dev
        raise RuntimeError(f"Could not find IPv4 default gateway in: {stdout.decode(errors='replace')!r}")

    async def start(self) -> None:
        resolved_ip = await self.resolve_proxy_ip_async()
        cfg = self.write_config(resolved_ip)
        gw, dev = await self._detect_default_route()
        commands = build_tun_route_commands(
            resolved_ip,
            gw,
            dev,
            tun_name=self.tun_name,
            tun_ipv4=self.tun_ipv4,
            bypass_cidrs=self.bypass_cidrs,
        )
        for cmd in commands:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                err_txt = stderr.decode(errors="replace").strip()
                # Ignore "File exists" when tun0 already exists on container restart.
                if not (cmd[:2] == ["ip", "tuntap"] and "File exists" in err_txt):
                    raise RuntimeError(f"Route command {' '.join(cmd)} failed: {err_txt}")

        # Prevent IPv6 direct egress from bypassing IPv4 tun0 when host Docker has IPv6 enabled.
        sysctl_cmds, fallback_v6_route, _ = build_tun_ipv6_guard_commands()
        v6_disabled = False
        if sysctl_cmds:
            all_sc_ok = True
            for sc_cmd in sysctl_cmds:
                try:
                    sc_proc = await asyncio.create_subprocess_exec(
                        *sc_cmd,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    if await sc_proc.wait() != 0:
                        all_sc_ok = False
                        break
                except OSError:
                    all_sc_ok = False
                    break
            v6_disabled = all_sc_ok
        if not v6_disabled:
            with contextlib.suppress(OSError):
                r6_proc = await asyncio.create_subprocess_exec(
                    *fallback_v6_route,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                if await r6_proc.wait() == 0:
                    self._ipv6_route_installed = True

        logger.info("Starting %s for %s via %s", self.binary, self.proxy.redaction_safe_uri, self.tun_name)
        self._proc = await asyncio.create_subprocess_exec(
            self.binary,
            str(cfg),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        if self._proc.stderr is not None:
            self._stderr_task = asyncio.create_task(
                self._drain_stderr(self._proc.stderr),
                name="tun2socks-stderr",
            )

    async def stop(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()
                await self._proc.wait()
        self._proc = None

        if self._stderr_task is not None:
            self._stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._stderr_task
            self._stderr_task = None

        if self._ipv6_route_installed:
            self._ipv6_route_installed = False
            _, _, teardown_v6 = build_tun_ipv6_guard_commands()
            with contextlib.suppress(OSError):
                p6 = await asyncio.create_subprocess_exec(
                    *teardown_v6,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await p6.wait()

        if self.resolved_ip:
            for cmd in build_tun_teardown_commands(self.resolved_ip, tun_name=self.tun_name):
                with contextlib.suppress(OSError):
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await proc.wait()


@dataclass
class SupervisorConfig:
    """Configuration for the container desktop & WeChat process supervisor."""

    display: str = ":1"
    vnc_geometry: str = "1280x800"
    vnc_depth: int = 24
    novnc_host: str = "127.0.0.1"
    novnc_port: int = 6080
    novnc_token: str = ""
    vnc_port: int = 5901
    wechat_bin: str = "/opt/wechat/wechat"
    wechat_home: Path = field(default_factory=lambda: Path("/var/lib/wechat"))
    wechat_proxy: str = ""
    tun_ipv4: str = DEFAULT_TUN_IPV4
    bypass_cidrs: tuple[str, ...] = DEFAULT_BYPASS_CIDRS
    novnc_web_dir: str = "/usr/share/novnc"
    tun_config_path: Path = field(default_factory=lambda: Path("/tmp/hev-socks5-tunnel.yaml"))
    restart_backoff_sec: float = 2.0
    enable_virtual_mic: bool = True
    pulse_sink_name: str = DEFAULT_PULSE_SINK
    pulse_source_name: str = DEFAULT_PULSE_SOURCE
    pulse_output_sink_name: str = DEFAULT_PULSE_OUT_SINK


def build_xvnc_cmd(config: SupervisorConfig) -> list[str]:
    return [
        "Xtigervnc",
        config.display,
        "-geometry",
        config.vnc_geometry,
        "-depth",
        str(config.vnc_depth),
        "-localhost",
        "-SecurityTypes",
        "None",
        "-AlwaysShared",
        "-rfbport",
        str(config.vnc_port),
    ]


def build_websockify_cmd(config: SupervisorConfig) -> list[str]:
    return [
        "websockify",
        f"--web={config.novnc_web_dir}",
        f"{config.novnc_host}:{config.novnc_port}",
        f"127.0.0.1:{config.vnc_port}",
    ]


def build_wechat_cmd(config: SupervisorConfig) -> list[str]:
    return [config.wechat_bin]


_WECHAT_APPEX_WRAPPER_SCRIPT = (
    '#!/bin/sh\nexec "$(dirname "$0")/WeChatAppEx.bin" --no-sandbox --disable-gpu --renderer-process-limit=3 "$@"\n'
)
_APPEX_OPEN_WINDOW_TITLE_TOKENS: tuple[str, ...] = (
    "视频号",
    "channels",
    "小程序",
    "mini program",
    "miniprogram",
    "搜一搜",
    "看一看",
)
_PROC_VMRSS_RE = re.compile(r"^VmRSS:\s*(\d+)\s*kB", re.MULTILINE)
_PROC_STATE_RE = re.compile(r"^State:\s*([A-Za-z])", re.MULTILINE)


def ensure_wechat_appex_no_sandbox_wrapper(
    wechat_bin: str | Path = "/opt/wechat/wechat",
    wechat_home: str | Path = "/var/lib/wechat",
    *,
    force: bool = False,
) -> list[Path]:
    """Wrap `WeChatAppEx` with container-safe flags (`--no-sandbox --disable-gpu --renderer-process-limit=3`).

    Why this is required:
    Official Linux WeChat 4.x spawns `/opt/wechat/RadiumWMPF/runtime/WeChatAppEx` (Chromium/WMPF)
    without `--no-sandbox` to render Channels (`视频号`), Mini-Programs, and built-in web views.
    Inside headless Docker containers (running as `root` with 2 GiB RAM and no hardware GPU):
    - Missing `--no-sandbox` causes immediate Chromium abort (`crbug.com/638180`).
    - Unbounded renderer pools + SwiftShader software GPU can leak 20+ renderer processes, pinning
      CPU at 700%+ and triggering hard 2 GiB cgroup OOM kills that break all popups.
    Matches the upstream Flathub `com.tencent.WeChat` wrapper pattern while keeping `WeChatAppEx.bin`
    100% bit-for-bit unmodified and zero-injection pure, and idempotently upgrades older wrappers.
    """
    geteuid = getattr(os, "geteuid", None)
    is_root = bool(callable(geteuid) and geteuid() == 0)
    in_container = is_root or Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    if not force and not in_container:
        return []

    candidates: list[Path] = []
    seen: set[Path] = set()
    wbin = Path(wechat_bin)
    for base_dir in (wbin.parent, wbin.resolve().parent if wbin.exists() else wbin.parent):
        cand = base_dir / "RadiumWMPF" / "runtime" / "WeChatAppEx"
        if cand not in seen:
            seen.add(cand)
            candidates.append(cand)

    xwechat_dir = Path(wechat_home) / ".xwechat"
    if xwechat_dir.is_dir():
        with contextlib.suppress(OSError):
            for hot_cand in xwechat_dir.rglob("WeChatAppEx"):
                if hot_cand not in seen:
                    seen.add(hot_cand)
                    candidates.append(hot_cand)

    wrapped: list[Path] = []
    for appex_path in candidates:
        try:
            if not appex_path.is_file() or appex_path.is_symlink():
                continue
            bin_path = appex_path.with_name("WeChatAppEx.bin")
            with appex_path.open("rb") as fh:
                head = fh.read(256)
            if head[:4] == b"\x7fELF":
                os.replace(appex_path, bin_path)
            elif head.startswith(b"#!/bin/sh") and b"WeChatAppEx.bin" in head and bin_path.is_file():
                current_txt = appex_path.read_text(encoding="utf-8", errors="ignore")
                if current_txt == _WECHAT_APPEX_WRAPPER_SCRIPT:
                    continue
            else:
                continue
            with appex_path.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(_WECHAT_APPEX_WRAPPER_SCRIPT)
            os.chmod(appex_path, 0o755)
            wrapped.append(appex_path)
            logger.info("Configured container WeChatAppEx launcher for %s -> %s", appex_path, bin_path.name)
        except OSError as exc:
            logger.warning("Could not configure WeChatAppEx container launcher at %s: %s", appex_path, exc)

    return wrapped


def query_visible_x11_windows_with_pids(
    display: str = ":1",
    *,
    timeout_sec: float = 2.0,
) -> tuple[set[int], tuple[str, ...]] | None:
    """Return `(visible_window_pids, visible_window_titles)` via `xdotool`, or `None` on failure (fail-safe)."""
    if not shutil.which("xdotool"):
        return None
    env = dict(os.environ)
    env["DISPLAY"] = display
    wids: list[str] = []
    seen_wids: set[str] = set()
    any_ok = False
    for flag in ("--class", "--name"):
        try:
            res = subprocess.run(
                ["xdotool", "search", "--onlyvisible", flag, "."],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            if res.returncode == 0 or res.stdout.strip():
                any_ok = True
            for line in res.stdout.splitlines():
                wid = line.strip()
                if wid.isdigit() and wid not in seen_wids:
                    seen_wids.add(wid)
                    wids.append(wid)
        except Exception:
            return None
    if not any_ok and not wids:
        return None

    pids: set[int] = set()
    titles: list[str] = []
    for wid in wids:
        try:
            p_res = subprocess.run(
                ["xdotool", "getwindowpid", wid],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            p_txt = p_res.stdout.strip()
            if p_txt.isdigit():
                pids.add(int(p_txt, 10))
            t_res = subprocess.run(
                ["xdotool", "getwindowname", wid],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            title = t_res.stdout.strip()
            titles.append(title)
        except Exception:
            return None
    return pids, tuple(titles)


def reap_idle_wechat_appex_renderers(
    *,
    proc_root: Path = Path("/proc"),
    visible_window_pids: set[int] | None,
    visible_window_titles: Sequence[str] = (),
    max_idle_renderers: int = 2,
    max_idle_rss_mb: float = 180.0,
    min_age_sec: float = 60.0,
    force_reap_all: bool = False,
    include_browser: bool = False,
    kill_fn: Callable[[int, int], None] | None = None,
    clk_tck: int | None = None,
) -> list[int]:
    """Reclaim leaked idle `WeChatAppEx.bin` renderer (and optionally full browser/helper tree) when no AppEx window is visible.

    Safety invariants:
    - Fails safe (reaps nothing) if `visible_window_pids is None` (X11 probe failed), if ANY visible
      X11 window belongs to a `WeChatAppEx` process, or if any visible window title looks like Channels
      or a Mini-Program.
    - NEVER signals `wechat` main process, `wxocr`, `wxplayer`, or `wxutility`.
    - Always ignores zombie/dead (`Z`/`X`) or empty-cmdline processes so dead children are never signalled.
    - By default (`include_browser=False`), ONLY reaps `--type=renderer` processes, leaving the resident
      `WeChatAppEx.bin` browser/zygote/utility/gpu host alive so Chromium immediately `waitpid()`s exited
      renderers without leaking zombies or tripping Linux WeChat 4.x `RadiumWMPF`'s ~10-restart crash-loop
      breaker (which permanently disables Channels/Mini-Program popups until `wechat` itself restarts).
    """
    if visible_window_pids is None:
        return []
    root = Path(proc_root)
    if not root.is_dir():
        return []

    for title in visible_window_titles:
        tl = (title or "").strip().lower()
        if any(tok in tl for tok in _APPEX_OPEN_WINDOW_TITLE_TOKENS):
            return []

    uptime_sec: float | None = None
    try:
        up_txt = (root / "uptime").read_text(encoding="utf-8", errors="ignore").split()
        if up_txt:
            uptime_sec = float(up_txt[0])
    except (OSError, ValueError):
        uptime_sec = None

    eff_tck = clk_tck
    if eff_tck is None:
        sysconf = getattr(os, "sysconf", None)
        if callable(sysconf):
            with contextlib.suppress(ValueError, OSError):
                eff_tck = int(sysconf("SC_CLK_TCK"))
        if not eff_tck or eff_tck <= 0:
            eff_tck = 100

    appex_all_pids: set[int] = set()
    # (pid, rss_mb, age_sec_or_None)
    browser_procs: list[tuple[int, float, float | None]] = []
    helper_procs: list[tuple[int, float, float | None]] = []
    renderers: list[tuple[int, float, float | None]] = []
    self_pid = os.getpid()

    try:
        entries = list(root.iterdir())
    except OSError:
        return []

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name, 10)
        if pid <= 1 or pid == self_pid:
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip().lower()
            cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore").lower()
        except OSError:
            continue
        if not cmd.strip():
            # Live WeChatAppEx processes always have a non-empty cmdline; empty cmdline indicates a zombie or kernel thread.
            continue
        combined = f"{comm} {cmd}"
        if "python" in combined or "wechat_box" in combined or "tg_bridge" in combined:
            continue
        if "wechatappex" not in combined and "radiumwmpf" not in combined:
            continue
        if comm.startswith(("chrome_crashpad", "crashpad_handl")) or "crashpad_handler" in cmd or "--type=crashpad-handler" in cmd:
            continue

        proc_state = ""
        age_sec: float | None = None
        try:
            stat_tail = (entry / "stat").read_text(encoding="utf-8", errors="ignore").rpartition(")")[2].split()
            if stat_tail:
                proc_state = stat_tail[0]
            if uptime_sec is not None and len(stat_tail) > 19 and stat_tail[19].isdigit():
                start_sec = int(stat_tail[19], 10) / float(eff_tck)
                age_sec = max(0.0, uptime_sec - start_sec)
        except (OSError, ValueError):
            pass
        if proc_state in {"Z", "X", "x"}:
            continue

        rss_mb = 0.0
        try:
            st_txt = (entry / "status").read_text(encoding="utf-8", errors="ignore")
            m_state = _PROC_STATE_RE.search(st_txt)
            if m_state and m_state.group(1) in {"Z", "X", "x"}:
                continue
            m_rss = _PROC_VMRSS_RE.search(st_txt)
            if m_rss:
                rss_mb = int(m_rss.group(1), 10) / 1024.0
        except OSError:
            pass

        appex_all_pids.add(pid)

        if "--type=" not in cmd:
            browser_procs.append((pid, rss_mb, age_sec))
        elif "--type=renderer" in cmd:
            renderers.append((pid, rss_mb, age_sec))
        else:
            helper_procs.append((pid, rss_mb, age_sec))

    if not renderers and not (include_browser and (browser_procs or helper_procs)):
        return []
    if visible_window_pids & appex_all_pids:
        return []

    total_renderer_rss_mb = sum(r[1] for r in renderers)
    total_tree_rss_mb = (
        total_renderer_rss_mb
        + sum(p[1] for p in browser_procs)
        + sum(p[1] for p in helper_procs)
    )
    effective_rss_mb = total_tree_rss_mb if include_browser else total_renderer_rss_mb

    if not force_reap_all and len(renderers) <= max_idle_renderers and effective_rss_mb < max_idle_rss_mb:
        return []

    # When tearing down the browser/helper tree on periodic idle hygiene, spare the entire tree
    # if ANY AppEx process just started (< min_age_sec) so a freshly clicked window is never killed
    # before its X11 surface maps.
    if include_browser and not force_reap_all and min_age_sec > 0.0:
        for _pid, _rss, age_sec in (*browser_procs, *helper_procs, *renderers):
            if age_sec is not None and age_sec < min_age_sec:
                return []

    renderers.sort(key=lambda item: item[0])
    sig_fn = os.kill if kill_fn is None else kill_fn
    reaped: list[int] = []
    for pid, _rss_mb, age_sec in renderers:
        if min_age_sec > 0.0 and age_sec is not None and age_sec < min_age_sec:
            continue
        try:
            sig_fn(pid, signal.SIGTERM)
            reaped.append(pid)
        except OSError:
            continue

    if include_browser:
        for pid, _rss_mb, age_sec in sorted((*helper_procs, *browser_procs), key=lambda item: item[0]):
            if not force_reap_all and min_age_sec > 0.0 and age_sec is not None and age_sec < min_age_sec:
                continue
            try:
                sig_fn(pid, signal.SIGTERM)
                reaped.append(pid)
            except OSError:
                continue

    if reaped:
        logger.info(
            "Reaped %d idle WeChatAppEx process(es) (renderer_rss=%.1fMB, tree_rss=%.1fMB, force=%s, include_browser=%s, pids=%s)",
            len(reaped),
            total_renderer_rss_mb,
            total_tree_rss_mb,
            force_reap_all,
            include_browser,
            reaped,
        )
    return reaped


def _find_atspi_launcher() -> str | None:
    candidates = [
        "/usr/libexec/at-spi-bus-launcher",
        "/usr/lib/at-spi2-core/at-spi-bus-launcher",
        shutil.which("at-spi-bus-launcher") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _display_socket_path(display: str) -> Path | None:
    """Resolve an X11 DISPLAY like ':1' or ':1.0' to its Unix socket '/tmp/.X11-unix/X1'."""
    raw = (display or "").strip()
    if ":" not in raw:
        return None
    disp_part = raw.rsplit(":", 1)[-1].split(".", 1)[0].strip()
    if not disp_part.isdigit():
        return None
    return Path(f"/tmp/.X11-unix/X{disp_part}")


class ProcessSupervisor:
    """Supervises D-Bus, Xtigervnc, openbox, noVNC, AT-SPI2, optional tun2socks, and WeChat 4.x."""

    def __init__(self, config: SupervisorConfig | None = None) -> None:
        self.config = config or SupervisorConfig()
        self._started_at = time.monotonic()
        self._stopping = False
        self._dbus_address: str | None = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        self._support_procs: dict[str, asyncio.subprocess.Process] = {}
        self._support_specs: dict[str, tuple[list[str], dict[str, str] | None]] = {}
        self._support_backoff: dict[str, float] = {}
        self._support_next_retry: dict[str, float] = {}
        self._wechat_proc: asyncio.subprocess.Process | None = None
        self._wechat_stderr_tail: deque[str] = deque(maxlen=12)
        self._wechat_stderr_task: asyncio.Task[None] | None = None
        self._tun_manager: Tun2SocksManager | None = None
        self._tun_backoff: float = self.config.restart_backoff_sec
        self._tun_next_retry: float = 0.0
        self._watchdog_task: asyncio.Task[None] | None = None
        self._virtual_mic_ready = False
        self._spawn_lock = asyncio.Lock()
        self._restart_epoch: int = 0
        self._pulse_env: dict[str, str] | None = None
        self._xdg_runtime_dir: str | None = None
        self._pulse_server: str | None = None
        self._pulse_cookie: str | None = None
        self._novnc_server: Any = None
        self._novnc_token: str = (self.config.novnc_token or "").strip() or secrets.token_urlsafe(24)

    def is_healthy(self) -> tuple[bool, list[str]]:
        """Report whether all active supervised daemons are running cleanly."""
        reasons: list[str] = []
        if self._stopping:
            reasons.append("supervisor_stopping")
        for name, proc in self._support_procs.items():
            if proc.returncode is not None:
                reasons.append(f"{name}_dead")
        if self._tun_manager is not None and not self._tun_manager.is_running:
            reasons.append("tun2socks_dead")
        if self._wechat_proc is not None and self._wechat_proc.returncode is not None:
            reasons.append("wechat_dead")
        return (len(reasons) == 0, reasons)

    @property
    def virtual_mic_ready(self) -> bool:
        return self._virtual_mic_ready

    @property
    def wechat_pid(self) -> int | None:
        if self._wechat_proc is not None and self._wechat_proc.returncode is None:
            return self._wechat_proc.pid
        return None

    @property
    def is_wechat_running(self) -> bool:
        return self.wechat_pid is not None

    @property
    def proxy_mode(self) -> str:
        return "tun2socks" if self.config.wechat_proxy.strip() else "direct"

    @property
    def vnc_listen(self) -> str:
        return f"{self.config.novnc_host}:{self.config.novnc_port}"

    @property
    def novnc_token(self) -> str:
        return self._novnc_token

    @property
    def uptime_sec(self) -> float:
        return round(max(0.0, time.monotonic() - self._started_at), 2)

    @property
    def dbus_address(self) -> str | None:
        return self._dbus_address

    @property
    def pulse_client_env(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self._xdg_runtime_dir:
            out["XDG_RUNTIME_DIR"] = self._xdg_runtime_dir
        if self._pulse_server:
            out["PULSE_SERVER"] = self._pulse_server
        if self._pulse_cookie:
            out["PULSE_COOKIE"] = self._pulse_cookie
        return out

    def build_wechat_env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        """Build and verify the sanitized environment for /opt/wechat/wechat."""
        effective_out_sink = (self.config.pulse_output_sink_name or "").strip() or self.config.pulse_sink_name
        return sanitize_wechat_env(
            base_env,
            display=self.config.display,
            wechat_home=self.config.wechat_home,
            dbus_address=self._dbus_address,
            pulse_source=self.config.pulse_source_name if self._virtual_mic_ready else None,
            pulse_sink=effective_out_sink if self._virtual_mic_ready else None,
            pulse_server=self._pulse_server if self._virtual_mic_ready else None,
            xdg_runtime_dir=self._xdg_runtime_dir if self._virtual_mic_ready else None,
        )

    async def _start_pulseaudio_virtual_mic(self, env: dict[str, str]) -> None:
        if not self.config.enable_virtual_mic:
            return
        if shutil.which("pulseaudio") is None or shutil.which("pactl") is None:
            logger.debug("pulseaudio/pactl not installed; skipping virtual microphone setup")
            return

        raw_xdg = (env.get("XDG_RUNTIME_DIR") or "").strip()
        runtime_dir = (
            Path(raw_xdg)
            if raw_xdg
            else (Path(tempfile.gettempdir()) / f"wxbox-pulse-{os.getpid()}")
        )
        pulse_runtime_dir = runtime_dir / "pulse"
        pulse_home_dir = runtime_dir / "home"
        pulse_cfg_dir = runtime_dir / "config"
        pulse_state_dir = runtime_dir / "state"
        with contextlib.suppress(OSError):
            for sub_dir in (runtime_dir, pulse_runtime_dir, pulse_home_dir, pulse_cfg_dir, pulse_state_dir):
                sub_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(sub_dir, 0o700)
            (pulse_runtime_dir / "pid").unlink(missing_ok=True)
            (pulse_runtime_dir / "native").unlink(missing_ok=True)

        # Clean stale persistent bind-mount `~/.config/pulse/*-runtime` symlinks/PIDs across container restarts
        legacy_pulse_cfg = Path(self.config.wechat_home) / ".config" / "pulse"
        if legacy_pulse_cfg.is_dir():
            with contextlib.suppress(OSError):
                for entry in legacy_pulse_cfg.iterdir():
                    if entry.name.endswith("-runtime") or entry.name == "pid":
                        if entry.is_symlink() or entry.is_file():
                            entry.unlink(missing_ok=True)

        socket_path = (pulse_runtime_dir / "native").as_posix()
        cookie_path = (pulse_runtime_dir / "cookie").as_posix()
        pulse_server = f"unix:{socket_path}"
        pa_env = dict(env)
        pa_env["HOME"] = pulse_home_dir.as_posix()
        pa_env["XDG_CONFIG_HOME"] = pulse_cfg_dir.as_posix()
        pa_env["XDG_RUNTIME_DIR"] = runtime_dir.as_posix()
        pa_env["PULSE_RUNTIME_PATH"] = pulse_runtime_dir.as_posix()
        pa_env["PULSE_STATE_PATH"] = pulse_state_dir.as_posix()
        pa_env["PULSE_COOKIE"] = cookie_path
        pa_env["PULSE_SERVER"] = pulse_server

        self._pulse_env = dict(pa_env)
        self._virtual_mic_ready = False
        await self._spawn_support(
            "pulseaudio",
            [
                "pulseaudio",
                "-n",
                "--daemonize=no",
                "--exit-idle-time=-1",
                "--disallow-exit",
                "--no-cpu-limit",
                "--disable-shm=yes",
                "--resample-method=speex-fixed-1",
                f"--load=module-native-protocol-unix auth-anonymous=1 socket={socket_path}",
            ],
            env=pa_env,
        )

        ready = False
        for _ in range(20):
            proc = await asyncio.create_subprocess_exec(
                "pactl",
                "info",
                env=pa_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if await proc.wait() == 0:
                ready = True
                break
            await asyncio.sleep(0.1)

        if not ready:
            logger.warning("PulseAudio server did not become ready; native voice bar sending unavailable")
            return

        for cmd in build_pulseaudio_setup_commands(
            sink_name=self.config.pulse_sink_name,
            source_name=self.config.pulse_source_name,
            output_sink_name=self.config.pulse_output_sink_name,
        ):
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                env=pa_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                logger.warning(
                    "pactl command %r returned %s: %s",
                    " ".join(cmd),
                    proc.returncode,
                    stderr.decode(errors="replace").strip(),
                )
                return

        self._xdg_runtime_dir = runtime_dir.as_posix()
        self._pulse_server = pulse_server
        self._pulse_cookie = cookie_path
        self._virtual_mic_ready = True
        if "pulseaudio" in self._support_procs:
            os.environ["XDG_RUNTIME_DIR"] = self._xdg_runtime_dir
            os.environ["PULSE_SERVER"] = self._pulse_server
        logger.info(
            "PulseAudio virtual audio ready (server=%s, mic_feed=%s -> source=%s, out_sink=%s)",
            pulse_server,
            self.config.pulse_sink_name,
            self.config.pulse_source_name,
            self.config.pulse_output_sink_name,
        )

    async def _start_dbus_session(self) -> None:
        if self._dbus_address:
            return
        if not shutil.which("dbus-daemon"):
            logger.warning("dbus-daemon not found; skipping session D-Bus launch")
            return
        read_fd, write_fd = os.pipe()
        try:
            proc = await asyncio.create_subprocess_exec(
                "dbus-daemon",
                "--session",
                "--nofork",
                "--nopidfile",
                f"--print-address={write_fd}",
                pass_fds=(write_fd,),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            os.close(write_fd)
            write_fd = -1
            loop = asyncio.get_running_loop()
            addr_bytes = await loop.run_in_executor(None, os.read, read_fd, 4096)
            addr = addr_bytes.decode("utf-8", errors="replace").strip()
            if addr:
                self._dbus_address = addr
                os.environ["DBUS_SESSION_BUS_ADDRESS"] = addr
                logger.info("Started session D-Bus at %s", addr)
            self._support_procs["dbus"] = proc
        finally:
            if write_fd >= 0:
                os.close(write_fd)
            os.close(read_fd)

    async def _spawn_support(self, name: str, cmd: list[str], env: dict[str, str] | None = None) -> None:
        exe = cmd[0]
        if not (os.path.isabs(exe) and os.path.exists(exe)) and shutil.which(exe) is None:
            logger.warning("Skipping support service %s: executable %r not found", name, exe)
            return
        logger.info("Starting %s: %s", name, " ".join(cmd))
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._support_procs[name] = proc
        self._support_specs[name] = (list(cmd), dict(env) if env is not None else None)
        self._support_backoff[name] = self.config.restart_backoff_sec
        self._support_next_retry[name] = 0.0

    async def _wait_for_x11_ready(self, *, timeout: float = 3.0, interval: float = 0.05) -> bool:
        """Poll for the X11 Unix socket to appear instead of using a blind fixed sleep."""
        xvnc = self._support_procs.get("xvnc")
        if xvnc is None:
            return False
        sock_path = _display_socket_path(self.config.display)
        if sock_path is None:
            return False
        deadline = time.monotonic() + max(0.05, timeout)
        while time.monotonic() < deadline:
            if sock_path.exists():
                return True
            if xvnc.returncode is not None:
                logger.warning("xvnc exited early (rc=%s) while waiting for %s", xvnc.returncode, sock_path)
                return False
            await asyncio.sleep(interval)
        logger.warning("Timed out waiting %.1fs for X11 socket %s; continuing startup", timeout, sock_path)
        return False

    async def _drain_wechat_stderr(self, stream: asyncio.StreamReader, tail: deque[str]) -> None:
        """Drain WeChat stderr in 4 KiB chunks so noisy Qt/Chromium logs never block the pipe."""
        pending = ""
        try:
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    rem = pending.strip()
                    if rem:
                        tail.append(rem[:240])
                    break
                text = pending + chunk.decode("utf-8", errors="replace")
                lines = text.splitlines(keepends=True)
                pending = ""
                for raw_line in lines:
                    if raw_line.endswith(("\n", "\r")):
                        clean = raw_line.strip()
                        if clean:
                            tail.append(clean[:240])
                            if any(
                                tok in clean
                                for tok in (
                                    "FATAL:",
                                    "WeChatAppEx",
                                    "RadiumWMPF",
                                    "No usable sandbox",
                                    "Running as root",
                                    "--no-sandbox",
                                    "Check failed:",
                                    "cannot open shared object",
                                    "error while loading shared libraries",
                                )
                            ):
                                logger.warning("WeChat subprocess stderr: %s", clean[:240])
                    else:
                        pending = raw_line[-512:]
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("WeChat stderr drain stopped", exc_info=True)

    async def _cancel_wechat_stderr_task(self) -> None:
        task = self._wechat_stderr_task
        self._wechat_stderr_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _spawn_wechat(self) -> int | None:
        cmd = build_wechat_cmd(self.config)
        env = self.build_wechat_env()
        verify_clean_wechat_env(env)
        if not os.path.exists(cmd[0]) and shutil.which(cmd[0]) is None:
            logger.warning("WeChat binary %r not found; supervisor running without WeChat process", cmd[0])
            return None
        ensure_wechat_appex_no_sandbox_wrapper(cmd[0], self.config.wechat_home)
        await self._cancel_wechat_stderr_task()
        self._wechat_stderr_tail.clear()
        logger.info("Launching unmodified WeChat binary %s on DISPLAY=%s", cmd[0], self.config.display)
        self._wechat_proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        if self._wechat_proc.stderr is not None:
            self._wechat_stderr_task = asyncio.create_task(
                self._drain_wechat_stderr(self._wechat_proc.stderr, self._wechat_stderr_tail),
                name="wechat-stderr",
            )
        return self._wechat_proc.pid

    async def _supervise_support_daemons_once(self) -> None:
        now = time.monotonic()
        for name in ("xvnc", "openbox", "atspi", "pulseaudio"):
            proc = self._support_procs.get(name)
            if proc is None:
                continue
            if proc.returncode is None:
                self._support_backoff[name] = self.config.restart_backoff_sec
                continue
            next_retry = self._support_next_retry.get(name, 0.0)
            if now < next_retry:
                continue
            spec = self._support_specs.get(name)
            if spec is None:
                continue
            cmd, env = spec
            backoff = self._support_backoff.get(name, self.config.restart_backoff_sec)
            next_backoff = min(backoff * 2.0, 30.0)
            logger.warning("Support daemon %s exited (rc=%s); restarting", name, proc.returncode)
            try:
                if name == "pulseaudio" and self._pulse_env is not None:
                    await self._start_pulseaudio_virtual_mic(self._pulse_env)
                else:
                    await self._spawn_support(name, cmd, env=env)
                    if name == "xvnc":
                        await self._wait_for_x11_ready()
                self._support_backoff[name] = next_backoff
                self._support_next_retry[name] = time.monotonic() + backoff
            except Exception:
                logger.exception("Failed to restart support daemon %s", name)
                self._support_backoff[name] = next_backoff
                self._support_next_retry[name] = time.monotonic() + next_backoff

        if self._tun_manager is not None:
            if self._tun_manager.is_running:
                self._tun_backoff = self.config.restart_backoff_sec
            elif now >= self._tun_next_retry:
                cur_tun_backoff = self._tun_backoff
                next_tun_backoff = min(cur_tun_backoff * 2.0, 30.0)
                logger.warning("tun2socks daemon exited; restarting")
                try:
                    await self._tun_manager.stop()
                    await self._tun_manager.start()
                    self._tun_backoff = next_tun_backoff
                    self._tun_next_retry = time.monotonic() + cur_tun_backoff
                except Exception:
                    logger.exception("Failed to restart tun2socks daemon")
                    self._tun_backoff = next_tun_backoff
                    self._tun_next_retry = time.monotonic() + next_tun_backoff

    async def _reap_idle_appex_once(self) -> list[int]:
        """Reclaim leaked idle `WeChatAppEx.bin --type=renderer` processes without killing the WMPF browser host."""
        vis = await asyncio.to_thread(
            query_visible_x11_windows_with_pids,
            self.config.display,
        )
        if vis is None:
            return []
        vis_pids, vis_titles = vis
        return await asyncio.to_thread(
            reap_idle_wechat_appex_renderers,
            visible_window_pids=vis_pids,
            visible_window_titles=vis_titles,
            max_idle_renderers=0,
            max_idle_rss_mb=120.0,
            min_age_sec=90.0,
            include_browser=False,
        )

    async def _wechat_watchdog(self) -> None:
        backoff = self.config.restart_backoff_sec
        check_interval = min(1.0, max(0.05, self.config.restart_backoff_sec))
        stable_window = max(10.0, self.config.restart_backoff_sec * 5.0)
        proc_seen_at = time.monotonic()
        last_appex_hygiene_at = time.monotonic()
        tracked_proc = self._wechat_proc
        while not self._stopping:
            await self._supervise_support_daemons_once()
            if self._stopping:
                break

            now_mono = time.monotonic()
            if (now_mono - last_appex_hygiene_at) >= 25.0:
                last_appex_hygiene_at = now_mono
                with contextlib.suppress(Exception):
                    await self._reap_idle_appex_once()

            proc = self._wechat_proc
            epoch = self._restart_epoch
            if proc is None:
                await asyncio.sleep(check_interval)
                continue
            if proc is not tracked_proc:
                tracked_proc = proc
                proc_seen_at = time.monotonic()

            if proc.returncode is None:
                if (time.monotonic() - proc_seen_at) >= stable_window:
                    backoff = self.config.restart_backoff_sec
                try:
                    await asyncio.wait_for(proc.wait(), timeout=check_interval)
                except TimeoutError:
                    continue

            if self._stopping:
                break
            # If restart_wechat() already replaced the process, do NOT double-spawn!
            if self._restart_epoch != epoch or self._wechat_proc is not proc:
                backoff = self.config.restart_backoff_sec
                tracked_proc = self._wechat_proc
                proc_seen_at = time.monotonic()
                continue

            if (time.monotonic() - proc_seen_at) >= stable_window:
                backoff = self.config.restart_backoff_sec

            stderr_task = self._wechat_stderr_task
            if stderr_task is not None and not stderr_task.done():
                with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
                    await asyncio.wait_for(asyncio.shield(stderr_task), timeout=0.2)

            rc = proc.returncode
            cur_backoff = backoff
            stderr_lines = list(self._wechat_stderr_tail)[-4:]
            if stderr_lines:
                logger.warning(
                    "WeChat process exited with code %s; restarting in %.1fs | stderr: %s",
                    rc,
                    cur_backoff,
                    " | ".join(stderr_lines),
                )
            else:
                logger.warning("WeChat process exited with code %s; restarting in %.1fs", rc, cur_backoff)
            await asyncio.sleep(cur_backoff)
            if self._stopping:
                break
            async with self._spawn_lock:
                if self._stopping:
                    break
                if self._restart_epoch != epoch or self._wechat_proc is not proc:
                    backoff = self.config.restart_backoff_sec
                    tracked_proc = self._wechat_proc
                    proc_seen_at = time.monotonic()
                    continue
                if self._wechat_proc is not None and self._wechat_proc.returncode is None:
                    continue
                try:
                    await self._spawn_wechat()
                    tracked_proc = self._wechat_proc
                    proc_seen_at = time.monotonic()
                    backoff = min(cur_backoff * 2.0, 30.0)
                except Exception:
                    logger.exception("Failed to restart WeChat process")
                    backoff = min(cur_backoff * 2.0, 30.0)

    async def start(self) -> None:
        """Start desktop stack, optional NIC-level tun2socks, AT-SPI2, and WeChat."""
        self._stopping = False
        self._started_at = time.monotonic()

        with contextlib.suppress(Exception):
            ensure_persistent_machine_id(self.config.wechat_home)

        if self.config.wechat_proxy.strip():
            self._tun_manager = Tun2SocksManager(
                self.config.wechat_proxy,
                config_path=self.config.tun_config_path,
                tun_ipv4=self.config.tun_ipv4,
                bypass_cidrs=self.config.bypass_cidrs,
            )
            await self._tun_manager.start()

        await self._start_dbus_session()
        base_env = self.build_wechat_env()

        await self._spawn_support("xvnc", build_xvnc_cmd(self.config), env=base_env)
        await self._wait_for_x11_ready()
        await self._spawn_support("openbox", ["openbox"], env=base_env)

        if self.config.novnc_port > 0 and Path(self.config.novnc_web_dir).is_dir():
            from wechat_box.novnc import NoVncServer

            novnc = NoVncServer(
                host=self.config.novnc_host,
                port=self.config.novnc_port,
                vnc_host="127.0.0.1",
                vnc_port=self.config.vnc_port,
                web_dir=self.config.novnc_web_dir,
                auth_token=self._novnc_token,
            )
            try:
                await novnc.start()
                self._novnc_server = novnc
            except Exception:
                logger.exception("Failed to start built-in noVNC server on %s", self.vnc_listen)

        atspi_launcher = _find_atspi_launcher()
        if atspi_launcher:
            await self._spawn_support("atspi", [atspi_launcher, "--launch-immediately"], env=base_env)
        else:
            logger.debug("at-spi-bus-launcher not found on host")

        await self._start_pulseaudio_virtual_mic(base_env)

        await asyncio.sleep(0.3)
        async with self._spawn_lock:
            await self._spawn_wechat()
        self._watchdog_task = asyncio.create_task(self._wechat_watchdog(), name="wechat-watchdog")

    async def restart_wechat(self) -> int | None:
        """Gracefully terminate and relaunch WeChat without racing the watchdog."""
        async with self._spawn_lock:
            self._restart_epoch += 1
            proc = self._wechat_proc
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
            return await self._spawn_wechat()

    async def stop(self) -> None:
        """Stop WeChat, watchdog, support services, and optional tun2socks cleanly."""
        self._stopping = True
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watchdog_task
            self._watchdog_task = None

        procs_to_stop: list[tuple[str, asyncio.subprocess.Process]] = []
        if self._wechat_proc is not None:
            procs_to_stop.append(("wechat", self._wechat_proc))
        for name in reversed(list(self._support_procs.keys())):
            procs_to_stop.append((name, self._support_procs[name]))

        for name, proc in procs_to_stop:
            if proc.returncode is None:
                logger.info("Stopping %s (pid=%s)", name, proc.pid)
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()

        self._wechat_proc = None
        await self._cancel_wechat_stderr_task()
        self._support_procs.clear()

        if self._novnc_server is not None:
            novnc, self._novnc_server = self._novnc_server, None
            with contextlib.suppress(Exception):
                await novnc.stop()

        if self._tun_manager is not None:
            await self._tun_manager.stop()
            self._tun_manager = None
