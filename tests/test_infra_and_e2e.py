"""Infrastructure, anti-goal compliance, Phase 0 diagnostic, and cross-service E2E tests."""

from __future__ import annotations

import importlib.util
import re
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_inspect_atspi():
    script_path = REPO_ROOT / "scripts" / "inspect_atspi.py"
    spec = importlib.util.spec_from_file_location("inspect_atspi", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["inspect_atspi"] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 1. Repository & Packaging Configuration
# ---------------------------------------------------------------------------


def test_pyproject_metadata_and_tooling() -> None:
    import tg_bridge
    import wechat_box

    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert project["requires-python"] == ">=3.12"
    assert re.fullmatch(r"\d+\.\d+\.\d+", project["version"])
    assert tg_bridge.__version__ == project["version"]
    assert wechat_box.__version__ == project["version"]

    deps_joined = "\n".join(project["dependencies"])
    for pkg in ("aiohttp", "httpx[socks]", "telethon", "cryptography", "zstandard", "Pillow", "segno"):
        assert pkg in deps_joined, f"Missing dependency {pkg} in pyproject.toml"

    pytest_cfg = data["tool"]["pytest"]["ini_options"]
    assert pytest_cfg["asyncio_mode"] == "auto"
    assert "." in pytest_cfg["pythonpath"]

    ruff_cfg = data["tool"]["ruff"]
    assert ruff_cfg["target-version"] == "py312"
    assert ruff_cfg["line-length"] == 120


def test_env_and_config_examples() -> None:
    env_text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    env_keys = {
        line.split("=", 1)[0].strip()
        for line in env_text.splitlines()
        if line.strip() and not line.lstrip().startswith("#") and "=" in line
    }
    expected_env_keys = {
        "TG_API_ID",
        "TG_API_HASH",
        "TG_BOT_TOKEN",
        "TG_PROXY",
        "WECHAT_PROXY",
        "NOVNC_PORT",
        "WECHAT_HOSTNAME",
        "WECHAT_DAT_AES_KEY",
        "TZ",
        "WECHAT_DEB_URL",
        "WECHAT_DEB_SHA256",
        "STT_API_KEY",
        "CF_ACCOUNT_ID",
        "CF_API_TOKEN",
        "CLOUDFLARE_TUNNEL_TOKEN",
    }
    assert env_keys == expected_env_keys, (
        f".env.example keys mismatch (must contain only secrets, proxies & host/build params): "
        f"extra={env_keys - expected_env_keys}, missing={expected_env_keys - env_keys}"
    )

    cfg = tomllib.loads((REPO_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    assert set(cfg.keys()) == {"bridge", "media", "logging"}, (
        f"config.example.toml should expose only user-facing sections, got: {sorted(cfg.keys())}"
    )

    # Zero overlap: secrets/proxies/host vars in .env.example must not be duplicated in config.example.toml
    flat_toml_keys = {f"{sec}.{k}" for sec, vals in cfg.items() if isinstance(vals, dict) for k in vals}
    for forbidden_dup in (
        "bridge.article_proxy",
        "bridge.call_relay_enabled",
        "media.call_relay_enabled",
        "bridge.novnc_port",
        "wechat_box.v4l2_device",
        "wechat_box.wechat_proxy",
        "telegram.api_id",
        "telegram.api_hash",
        "telegram.bot_token",
        "stt.api_key",
        "bridge.stt_api_key",
        "bridge.dashscope_api_key",
    ):
        assert forbidden_dup not in flat_toml_keys, f"Duplicate setting {forbidden_dup} found in config.example.toml"

    assert cfg["bridge"]["mode"] == "auto"
    assert cfg["bridge"]["voice_stt_auto"] == "non_muted"
    assert cfg["bridge"]["auto_relogin"] is False
    assert "voip_video_quality" not in cfg["media"]
    assert cfg["media"]["native_voice_out"] is True
    assert cfg["logging"]["level"] == "INFO"

    # Built-in defaults resolved cleanly even with the trimmed config.example.toml
    from tg_bridge.config import load_config
    from wechat_box.config import load_daemon_config

    dcfg = load_daemon_config(env={}, config_path=REPO_ROOT / "config.example.toml")
    assert dcfg.strict_title_verify is True
    assert dcfg.jitter_min_ms < dcfg.jitter_max_ms
    assert dcfg.start_from_high_watermark is True
    assert len(dcfg.wait_backoff_s) >= 3
    assert not hasattr(dcfg, "voip_video_quality")
    assert not hasattr(dcfg, "v4l2_device")

    bcfg = load_config(
        env={"TG_API_ID": "123", "TG_API_HASH": "hash", "TG_BOT_TOKEN": "1:tok"},
        dotenv_path=None,
        toml_path=REPO_ROOT / "config.example.toml",
    )
    assert not hasattr(bcfg, "article_proxy")
    assert not hasattr(bcfg, "call_relay_enabled")
    assert not hasattr(bcfg, "voip_video_quality")
    assert bcfg.tg_album_window_sec == pytest.approx(0.7)
    assert bcfg.auto_relogin is False
    assert bcfg.auto_relogin_delay_min_sec < bcfg.auto_relogin_delay_max_sec
    assert bcfg.auto_relogin_cooldown_sec == pytest.approx(3600.0)


# ---------------------------------------------------------------------------
# 2. Docker, Compose & Strict Anti-Goal Verification
# ---------------------------------------------------------------------------


def test_compose_topology_security_and_memory_budget() -> None:
    compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")

    # Required services
    for svc in ("token-init:", "wechat-box:", "tg-bridge:"):
        assert svc in compose_text

    # Stable customizable WeChat login device hostname
    assert "hostname: ${WECHAT_HOSTNAME:-wechat-linux}" in compose_text

    # Token & staging directory hardening (shared with unprivileged tg-bridge gid=10001, zero world permissions;
    # never rm wechatd.sock in token-init: recreating tg-bridge must not unlink a live wechat-box socket)
    assert "chmod 640 /run/wxbridge/token" in compose_text
    assert "chmod 2770 /run/wxbridge /run/wxbridge/staging" in compose_text
    assert "/run/wxbridge/staging" in compose_text
    assert "rm -f /run/wxbridge/wechatd.sock" not in compose_text

    # Localhost-only noVNC exposure (never 0.0.0.0 or public 5901)
    assert '127.0.0.1:${NOVNC_PORT:-6080}:6080' in compose_text
    assert "0.0.0.0:" not in compose_text
    assert ":5901" not in compose_text

    # Stability-first memory/SHM limits & init process reaping (2048m + 768m + optional 128m, shm 1024m)
    mem_limits = [int(m) for m in re.findall(r"mem_limit:\s*(\d+)m", compose_text)]
    assert mem_limits == [2048, 768, 128]
    assert "memory: 2048M" in compose_text
    assert "memory: 768M" in compose_text
    assert "memory: 128M" in compose_text
    assert "shm_size: 1024m" in compose_text
    assert compose_text.count("init: true") == 2

    # Optional Cloudflare Tunnel service: gated behind compose profile, isolated to tg_net, non-required token
    assert "cloudflared:" in compose_text
    assert "cloudflare/cloudflared:latest" in compose_text
    assert "profiles:\n      - cloudflare" in compose_text
    assert "TUNNEL_TOKEN: ${CLOUDFLARE_TUNNEL_TOKEN:-}" in compose_text
    assert "CLOUDFLARE_TUNNEL_TOKEN:?" not in compose_text
    cf_block = compose_text.split("cloudflared:", 1)[1].split("\nnetworks:", 1)[0]
    assert "- tg_net" in cf_block
    assert "wx_net" not in cf_block

    # Network isolation & NIC-level tun2socks capability (zero LD_PRELOAD)
    assert "wx_net" in compose_text
    assert "NET_ADMIN" in compose_text
    assert "/dev/net/tun:/dev/net/tun" in compose_text
    assert "/dev/video0" not in compose_text
    assert "WECHAT_V4L2_DEVICE" not in compose_text
    assert "CALL_RELAY_ENABLED" not in compose_text
    assert "LD_PRELOAD=" not in compose_text
    assert "proxychains" not in compose_text.lower()

    # Volume mounts (host dirs for persistent data, named volume for runtime IPC) & tg-bridge entrypoint
    assert "./wechat_home:/var/lib/wechat" in compose_text
    assert "./bridge_data:/app/data" in compose_text
    assert compose_text.count("wxbridge_run:/run/wxbridge") == 3
    assert "wxbridge_shm" not in compose_text
    assert compose_text.count("./config.toml:/etc/wxbridge/config.toml:ro") == 2
    assert '["python", "-m", "tg_bridge"]' in compose_text

    # Multi-arch compose: must not hardcode a single platform so amd64 & arm64 hosts pull natively
    assert "platform: linux/amd64" not in compose_text

    # Compose must not inject env defaults that shadow config.toml settings or removed ARTICLE_PROXY
    assert "ARTICLE_PROXY" not in compose_text
    for shadowed in (
        "BRIDGE_MODE:",
        "VNC_GEOMETRY:",
        "VOIP_VIDEO_QUALITY:",
        "VOIP_VIDEO_AUTO_ORIENTATION:",
        "CALL_RING_TIMEOUT_SEC:",
        "LOG_LEVEL:",
        "WECHATD_SOCK:",
        "VOICE_STT_AUTO:",
        "VOICE_STT_PROVIDER:",
    ):
        assert shadowed not in compose_text, f"compose.yaml should not shadow config.toml via {shadowed}"
    assert "STT_API_KEY: ${STT_API_KEY:-}" in compose_text
    assert "DASHSCOPE_API_KEY: ${DASHSCOPE_API_KEY:-}" in compose_text


def _split_dockerfile_stages(df_text: str) -> list[str]:
    """Split a multi-stage Dockerfile into its `FROM ...` stage blocks (respecting `\\` continuations)."""
    stages: list[list[str]] = []
    in_continuation = False
    for line in df_text.splitlines():
        if not in_continuation and re.match(r"^\s*FROM\s+", line, re.IGNORECASE):
            stages.append([line])
        elif stages:
            stages[-1].append(line)
        stripped = line.rstrip()
        if stripped.startswith("#"):
            continue
        in_continuation = stripped.endswith("\\")
    return ["\n".join(s) for s in stages]


def test_dockerfile_wechat_minimal_stack_and_anti_goals() -> None:
    df_text = (REPO_ROOT / "Dockerfile.wechat").read_text(encoding="utf-8")
    df_lower = df_text.lower()
    stages = _split_dockerfile_stages(df_text)

    assert len(stages) == 3, f"Expected 3-stage Dockerfile.wechat (novnc-fetcher, venv-builder, runtime), got {len(stages)}"
    novnc_stage, venv_stage, runtime_stage = stages
    novnc_stage_lower = novnc_stage.lower()
    venv_stage_lower = venv_stage.lower()
    runtime_stage_lower = runtime_stage.lower()

    # Keep Debian 12 Bookworm ABI across all stages for official WeChat .deb compatibility
    # and share the debian:bookworm-slim runtime base layer with tg-bridge
    assert "from python:3.12-slim-bookworm as novnc-fetcher" in novnc_stage_lower
    assert "from python:3.12-slim-bookworm as venv-builder" in venv_stage_lower
    assert runtime_stage_lower.splitlines()[0].strip() == "from debian:bookworm-slim"
    assert "--platform=linux/amd64" not in df_lower
    assert "arg targetarch" in df_lower
    assert "arg wechat_deb_url" in df_lower
    assert "arg wechat_deb_sha256" in df_lower
    assert "sha256sum -c" in df_lower
    assert "WeChatLinux_x86_64.deb" in runtime_stage
    assert "WeChatLinux_arm64.deb" in runtime_stage
    assert "hev-socks5-tunnel-linux-x86_64" in novnc_stage
    assert "hev-socks5-tunnel-linux-arm64" in novnc_stage
    assert "COPY --from=novnc-fetcher /out/hev-socks5-tunnel /usr/local/bin/hev-socks5-tunnel" in runtime_stage
    assert "MALLOC_MMAP_THRESHOLD_=131072" in runtime_stage
    assert "MALLOC_TRIM_THRESHOLD_=131072" in runtime_stage

    # Stage 1 (novnc-fetcher): standalone trimmed noVNC web assets + hev-socks5-tunnel (no VoIP ffmpeg)
    for token in (
        "https://github.com/novnc/noVNC/archive/refs/tags/v",
        "/out/novnc/vnc.html",
        "/out/novnc/po",
        "/out/hev-socks5-tunnel",
    ):
        assert token in novnc_stage, f"Missing {token!r} in Dockerfile.wechat novnc-fetcher stage"
    assert "ffmpeg" not in novnc_stage_lower
    assert "dpkg-deb" not in novnc_stage_lower

    # Stage 2 (venv-builder): uses image's Python 3.12 (never uv python install) with --no-cache,
    # omits unused httpx/segno/pycairo/numpy, builds minimal Pillow from source without libavif/freetype,
    # trims /usr/local Python runtime, strips ELF debug info, extracts PulseAudio-only ALSA modules,
    # and builds a 1 KB fonts-noto-cjk shim.
    assert "uv python install" not in df_lower
    assert "uv venv --python /usr/local/bin/python3.12 /opt/venv" in venv_stage
    assert "uv pip install --no-cache --compile-bytecode" in venv_stage
    assert "__pycache__" not in venv_stage
    assert "/opt/venv/bin/python -m compileall -q /app/wechat_box" in runtime_stage
    for token in (
        "libc6-dev",
        "libglib2.0-dev",
        "PyGObject>=3.42,<3.50",
        "rm -f /opt/venv/lib/python3.12/site-packages/gi/_gi_cairo*.so",
        "--no-binary Pillow",
        "-C freetype=disable",
        "sqlcipher3-binary",
        "sqlcipher3-wheels",
        "! test -d /opt/venv/lib/python3.12/site-packages/numpy",
        "! test -d /opt/venv/lib/python3.12/site-packages/httpx",
        "! test -d /opt/venv/lib/python3.12/site-packages/segno",
        "! test -d /opt/venv/lib/python3.12/site-packages/cairo",
        "! test -d /opt/venv/lib/python3.12/site-packages/pillow.libs",
        "rm -f /opt/venv/lib/python3.12/site-packages/zstandard/_cffi*.so",
        'find /opt/venv -type f -name "*.so*" -exec strip --strip-unneeded {} +',
        "/out/pyroot/usr/local/lib/python3.12/ensurepip",
        "apt-get download libasound2-plugins",
        "dpkg-deb -x",
        "libasound_module_*_pulse.so",
        "libasound_module_pcm_pulse.so",
        "Package: fonts-noto-cjk",
        "Version: 2:9999.0-1",
        "Depends: fonts-wqy-microhei",
        "Provides: fonts-noto-cjk-extra",
        "dpkg-deb --build /tmp/noto-shim /out/fonts-noto-cjk-shim.deb",
    ):
        assert token in venv_stage, f"Missing {token!r} in Dockerfile.wechat venv-builder stage"

    # Stage 3 (runtime): copies trimmed Python + artifacts cleanly, single apt+wechat+purge layer, official WeChat untouched
    for token in (
        "COPY --from=venv-builder /out/pyroot/usr/local /usr/local",
        "COPY --from=venv-builder /out/alsa-pulse/ /",
        "COPY --from=novnc-fetcher /out/novnc /usr/share/novnc",
        "COPY --from=venv-builder /opt/venv /opt/venv",
        "--mount=type=bind,from=venv-builder,source=/out/fonts-noto-cjk-shim.deb,target=/tmp/fonts-noto-cjk-shim.deb",
        "ldconfig",
        "dpkg -i /tmp/fonts-noto-cjk-shim.deb",
        "rm -f /usr/lib/*-linux-gnu/imlib2/loaders/ps.so",
        "dpkg --purge --force-depends",
        "libspectre1",
        "libgs10",
        "perl-modules-5.36",
        "python3.11",
    ):
        assert token in runtime_stage, f"Missing {token!r} in Dockerfile.wechat runtime stage"

    required_runtime_packages = (
        "ca-certificates",
        "tzdata",
        "libexpat1",
        "libffi8",
        "libsqlite3-0",
        "libssl3",
        "libuuid1",
        "libjpeg62-turbo",
        "libwebp7",
        "libwebpdemux2",
        "libwebpmux3",
        "tigervnc-standalone-server",
        "openbox",
        "dbus-x11",
        "at-spi2-core",
        "libatk-adaptor",
        "gir1.2-atspi-2.0",
        "libgirepository-1.0-1",
        "libxtst6",
        "xclip",
        "xdotool",
        "iproute2",
        "fonts-wqy-microhei",
        "libasound2",
        "pulseaudio",
        "pulseaudio-utils",
        "libxcb-shape0",
        "libxcb-shm0",
        "libxcb-xfixes0",
        "libxcb-cursor0",
        "libxcomposite1",
        "libxdamage1",
        "libxss1",
        "libvulkan1",
        "libwayland-client0",
        "libwayland-cursor0",
        "libwayland-egl1",
        "hev-socks5-tunnel",
    )
    for pkg in required_runtime_packages:
        assert pkg in runtime_stage, f"Missing required runtime component {pkg!r} in Dockerfile.wechat"

    # Unused iptables must not be installed in runtime stage
    assert "iptables" not in runtime_stage_lower

    # Build-time self-check covers noVNC, Pulse ALSA module, openbox, Xtigervnc,
    # zstandard, Atspi, SQLCipher 4, and WeChat ELF/dlopen stubs
    for check_token in (
        "test -f /usr/share/novnc/vnc.html",
        "! ldd /usr/lib/*-linux-gnu/alsa-lib/libasound_module_pcm_pulse.so | grep -q \"not found\"",
        "! ldd /usr/bin/openbox | grep -q \"not found\"",
        "openbox --version >/dev/null",
        "! ldd /usr/bin/Xtigervnc | grep -q \"not found\"",
        "wechat_box.novnc",
        "zstandard.ZstdDecompressor()",
        "gi.require_version('Atspi', '2.0')",
        "PRAGMA cipher_version",
        "isaac64_self_test()",
        "verify_wechat_runtime_deps()",
    ):
        assert check_token in runtime_stage, f"Missing runtime self-check {check_token!r} in Dockerfile.wechat"
    assert "ffmpeg" not in runtime_stage_lower

    # Anti-bloat & zero-modification invariants on final runtime stage (strip comment lines first)
    runtime_non_comment = "\n".join(
        line for line in runtime_stage_lower.splitlines() if not line.lstrip().startswith("#")
    )
    assert "astral-sh/uv" not in runtime_non_comment
    assert "/usr/local/bin/uv" not in runtime_non_comment
    assert "fonts-wqy-zenhei" not in runtime_non_comment
    assert "python3-gi" not in runtime_non_comment
    assert "libsqlcipher0" not in runtime_non_comment
    assert "strip " not in runtime_non_comment
    # NEVER touch, strip, or modify /opt/wechat in any command
    assert "/opt/wechat" not in runtime_non_comment
    # Apt install + WeChat install + bloat purge must happen in a single RUN layer
    runtime_run_blocks: list[str] = []
    cur_run: list[str] | None = None
    for line in runtime_non_comment.splitlines():
        if cur_run is not None:
            cur_run.append(line)
            if not line.rstrip().endswith("\\"):
                runtime_run_blocks.append("\n".join(cur_run))
                cur_run = None
        elif re.match(r"^\s*run\s+", line):
            if line.rstrip().endswith("\\"):
                cur_run = [line]
            else:
                runtime_run_blocks.append(line)
    if cur_run is not None:
        runtime_run_blocks.append("\n".join(cur_run))
    apt_wechat_runs = [b for b in runtime_run_blocks if "apt-get install" in b or "/tmp/wechat.deb" in b]
    assert len(apt_wechat_runs) == 1, (
        f"Expected single combined apt + WeChat + purge RUN layer in Dockerfile.wechat, got {len(apt_wechat_runs)}"
    )
    assert "dpkg --purge --force-depends" in apt_wechat_runs[0]
    assert "dpkg -i /tmp/fonts-noto-cjk-shim.deb" in apt_wechat_runs[0]
    # Apt install blocks in runtime stage must not pull bloated apt ffmpeg/novnc/websockify/sqlcipher/compilers
    runtime_apt_blocks = re.findall(r"apt-get install[^\n]*(?:\\\n[^\n]*)*", runtime_non_comment)
    assert runtime_apt_blocks, "Expected apt-get install in Dockerfile.wechat runtime stage"
    runtime_apt_joined = "\n".join(runtime_apt_blocks)
    for forbidden_apt in (
        "ffmpeg",
        "novnc",
        "websockify",
        "sqlcipher",
        "python3-gi",
        "fonts-noto-cjk",
        "fonts-wqy-zenhei",
        "libasound2-plugins",
        "gcc",
    ):
        assert not re.search(rf"(?<![a-z0-9_-]){re.escape(forbidden_apt)}(?![a-z0-9_-])", runtime_apt_joined), (
            f"Forbidden bloated apt package {forbidden_apt!r} found in Dockerfile.wechat runtime stage"
        )

    # Strip comment lines before checking global anti-goal package names
    non_comment = "\n".join(line for line in df_lower.splitlines() if not line.lstrip().startswith("#"))
    forbidden_tokens = (
        "xfce4",
        "selkies",
        "pytorch",
        "torch",
        "ultralytics",
        "yolo",
        "tesseract",
        "paddleocr",
        "easyocr",
        "frida",
        "gdb",
        "proxychains",
        "ld_preload",
    )
    for bad in forbidden_tokens:
        assert bad not in non_comment, f"Forbidden anti-goal token {bad!r} found in Dockerfile.wechat"

    # Entrypoint actively clears LD_PRELOAD / LD_AUDIT
    entrypoint = (REPO_ROOT / "docker" / "wechat-entrypoint.sh").read_text(encoding="utf-8")
    assert "unset LD_PRELOAD" in entrypoint
    assert "unset LD_AUDIT" in entrypoint
    assert "python -m wechat_box" in entrypoint

    # Openbox rc.xml is valid XML with deterministic borderless geometry
    rc_root = ET.fromstring((REPO_ROOT / "docker" / "openbox" / "rc.xml").read_text(encoding="utf-8"))
    ns = {"ob": "http://openbox.org/3.4/rc"}
    apps = rc_root.findall(".//ob:application", ns)
    assert len(apps) >= 1
    main_app = apps[0]
    assert main_app.findtext("ob:decor", namespaces=ns) == "no"
    assert main_app.findtext("ob:size/ob:width", namespaces=ns) == "1280"
    assert main_app.findtext("ob:size/ob:height", namespaces=ns) == "800"


def test_dockerfile_bridge_requirements() -> None:
    df_text = (REPO_ROOT / "Dockerfile.bridge").read_text(encoding="utf-8")
    stages = _split_dockerfile_stages(df_text)
    assert len(stages) == 3, (
        f"Expected 3-stage Dockerfile.bridge (ffmpeg-builder, builder, runtime), got {len(stages)}"
    )
    ffmpeg_stage, builder_stage, runtime_stage = stages
    ffmpeg_lower = ffmpeg_stage.lower()
    builder_lower = builder_stage.lower()
    runtime_lower = runtime_stage.lower()

    assert "from python:3.12-slim-bookworm as ffmpeg-builder" in ffmpeg_lower
    assert "from python:3.12-slim-bookworm as builder" in builder_lower
    assert runtime_lower.splitlines()[0].strip() == "from debian:bookworm-slim"

    # Stage 1 (ffmpeg-builder): purpose-built stripped FFmpeg replacing mwader/static-ffmpeg
    bridge_non_comment = "\n".join(
        line for line in df_text.lower().splitlines() if not line.lstrip().startswith("#")
    )
    assert "mwader/static-ffmpeg" not in bridge_non_comment
    for token in (
        "ARG TARGETARCH",
        'ARG FFMPEG_VERSION="7.1.1"',
        "libc6-dev",
        "zlib1g-dev",
        "libopus-dev",
        "libvpx-dev",
        "libmp3lame-dev",
        "libdav1d-dev",
        "https://ffmpeg.org/releases/ffmpeg-",
        '--pkg-config-flags="--static"',
        "--enable-static",
        "--disable-shared",
        "--disable-everything",
        "--disable-debug",
        "--disable-doc",
        "--disable-network",
        "--disable-ffplay",
        "--disable-ffprobe",
        "--disable-avdevice",
        "--disable-postproc",
        "--enable-small",
        "--enable-libopus",
        "--enable-libvpx",
        "--enable-libmp3lame",
        "--enable-libdav1d",
        "--enable-protocol=file,pipe",
        "alphamerge",
        "palettegen",
        "paletteuse",
        "premultiply",
        "unpremultiply",
        "tail -n 80 ffbuild/config.log",
        "strip --strip-unneeded ffmpeg",
        "install -m 0755 ffmpeg /usr/local/bin/ffmpeg",
    ):
        assert token in ffmpeg_stage, f"Missing {token!r} in Dockerfile.bridge ffmpeg-builder stage"

    # Stage 2 (builder): uv + build-essential + minimal source-built Pillow + trimmed Python + ELF strip (no cryptography)
    for token in (
        "UV_PYTHON_DOWNLOADS=never",
        "COPY --from=ghcr.io/astral-sh/uv:0.6 /uv /usr/local/bin/uv",
        "build-essential",
        "uv venv --python /usr/local/bin/python3.12 /opt/venv",
        "uv pip install --no-cache --compile-bytecode --python /opt/venv/bin/python",
        "pilk",
        "telethon",
        "cryptg",
        "rlottie-python",
        "curl_cffi",
        "python-socks[asyncio]",
        "--no-binary Pillow",
        "-C freetype=enable",
        "! test -d /opt/venv/lib/python3.12/site-packages/cryptography",
        "! test -d /opt/venv/lib/python3.12/site-packages/pillow.libs",
        "/out/pyroot/usr/local/lib/python3.12/ensurepip",
        'find /opt/venv -type f -name "*.so*" -exec strip --strip-unneeded {} +',
    ):
        assert token in builder_stage, f"Missing {token!r} in Dockerfile.bridge builder stage"
    assert "py-tgcalls" not in df_text.lower()
    assert "pytgcalls" not in df_text.lower()
    assert "ntgcalls" not in df_text.lower()
    assert "zstandard" not in df_text.lower()
    assert "__pycache__" not in builder_stage
    assert "/opt/venv/bin/python -m compileall -q /app/tg_bridge" in runtime_stage

    # Stage 3 (runtime): shared debian:bookworm-slim base, trimmed Python, custom FFmpeg, minimal Pillow libs & self-checks
    for token in (
        "COPY --from=builder /out/pyroot/usr/local /usr/local",
        "COPY --from=ffmpeg-builder /usr/local/bin/ffmpeg /usr/local/bin/ffmpeg",
        "COPY --from=builder /opt/venv /opt/venv",
        "MALLOC_MMAP_THRESHOLD_=131072",
        "MALLOC_TRIM_THRESHOLD_=131072",
        "ca-certificates",
        "tzdata",
        "libexpat1",
        "libffi8",
        "libsqlite3-0",
        "libssl3",
        "libjpeg62-turbo",
        "libwebp7",
        "libfreetype6",
        "gifsicle",
        "fonts-wqy-microhei",
        "fonts-noto-color-emoji",
        '! ldd /usr/local/bin/ffmpeg | grep -q "not found"',
        '! ldd /opt/venv/lib/python3.12/site-packages/PIL/_imaging*.so | grep -q "not found"',
        "ffmpeg -version >/dev/null",
        "_get_libcrypto_aes128",
        "libvpx-vp9",
        "libopus",
        "libmp3lame",
        "libdav1d",
        "alphamerge",
        "palettegen",
        "paletteuse",
        "yuva420p",
        "OggS",
        "RIFF",
        "GIF8",
        'CMD ["python", "-m", "tg_bridge"]',
    ):
        assert token in runtime_stage, f"Missing {token!r} in Dockerfile.bridge runtime stage"

    runtime_non_comment = "\n".join(
        line for line in runtime_lower.splitlines() if not line.lstrip().startswith("#")
    )
    assert "ffprobe" not in runtime_non_comment
    assert "astral-sh/uv" not in runtime_non_comment
    assert "/usr/local/bin/uv" not in runtime_non_comment
    assert "build-essential" not in runtime_non_comment
    assert "fonts-wqy-zenhei" not in runtime_non_comment
    assert "uv python install" not in df_text.lower()
    runtime_apt_blocks = re.findall(r"apt-get install[^\n]*(?:\\\n[^\n]*)*", runtime_non_comment)
    assert runtime_apt_blocks, "Expected apt-get install in Dockerfile.bridge runtime stage"
    runtime_apt_joined = "\n".join(runtime_apt_blocks)
    for forbidden_apt in ("ffmpeg", "fonts-wqy-zenhei"):
        assert not re.search(rf"(?<![a-z0-9_-]){re.escape(forbidden_apt)}(?![a-z0-9_-])", runtime_apt_joined), (
            f"Forbidden bloated apt package {forbidden_apt!r} found in Dockerfile.bridge runtime stage"
        )


def test_open_source_license_and_github_ghcr_workflow() -> None:
    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text

    compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "ghcr.io/speedupmaster/wechat-linux-tg-wechat-box:latest" in compose_text
    assert "ghcr.io/speedupmaster/wechat-linux-tg-tg-bridge:latest" in compose_text

    build_override = (REPO_ROOT / "compose.build.yaml").read_text(encoding="utf-8")
    assert "Dockerfile.wechat" in build_override
    assert "Dockerfile.bridge" in build_override
    assert "WeChatLinux_x86_64.deb" not in build_override

    wf_text = (REPO_ROOT / ".github" / "workflows" / "image.yml").read_text(encoding="utf-8")
    for token in (
        "ghcr.io/${{ github.repository_owner }}/${{ matrix.image_name }}",
        "wechat-linux-tg-wechat-box",
        "wechat-linux-tg-tg-bridge",
        "Dockerfile.wechat",
        "Dockerfile.bridge",
        "fonts-wqy-zenhei",
        "fonts-noto-color-emoji",
        "linux/amd64",
        "linux/arm64",
        "ubuntu-24.04-arm",
        "provenance: false",
        "sbom: false",
        "type=semver,pattern={{version}}",
        "docker buildx imagetools create",
        "Prune obsolete GHCR package versions",
        "startsWith(github.ref, 'refs/tags/v') || github.event_name == 'workflow_dispatch'",
        "uv run ruff check .",
        "uv run pytest -v",
    ):
        assert token in wf_text, f"Missing {token!r} in .github/workflows/image.yml"
    # Keep only latest and semver version tags (no sha-* tags) and only amd64/arm64 platforms
    assert "type=sha" not in wf_text
    assert "linux/386" not in wf_text
    assert "linux/arm/v7" not in wf_text
    assert (REPO_ROOT / "CHANGELOG.md").is_file()


def test_setup_script_migration_verifier() -> None:
    setup_text = (REPO_ROOT / "setup.sh").read_text(encoding="utf-8")
    for token in (
        "--migrate",
        "bridge.db",
        "user.session",
        "bot.session",
        "threads",
        "topics",
        "msgmap",
        "sent",
        "x86_64|amd64",
        "aarch64|arm64",
    ):
        assert token in setup_text
    assert "/oaforum" in setup_text
    assert "gh_" in setup_text
    assert '"wx_thread"' in setup_text
    assert "SwapTotal" in setup_text


# ---------------------------------------------------------------------------
# 3. Phase 0 Diagnostic Tool (scripts/inspect_atspi.py)
# ---------------------------------------------------------------------------


def test_inspect_atspi_proc_purity_clean() -> None:
    mod = _load_inspect_atspi()
    clean_maps = "\n".join(
        [
            "55e000000000-55e000100000 r-xp 00000000 08:01 1234 /opt/wechat/wechat",
            "7f1000000000-7f1000200000 r-xp 00000000 08:01 5678 /usr/lib/x86_64-linux-gnu/libc.so.6",
            "7f1000300000-7f1000400000 rw-p 00000000 00:00 0 [heap]",
        ]
    )
    clean_env = b"HOME=/var/lib/wechat\x00DISPLAY=:1\x00QT_ACCESSIBILITY=1\x00"

    report = mod.check_proc_purity(clean_maps, clean_env)
    assert report.is_pure is True
    assert report.violations == []
    assert report.loaded_libs_count == 1
    assert report.env_var_count == 3


@pytest.mark.parametrize(
    ("maps_line", "env_bytes", "expected_substr"),
    [
        (
            "7f1000000000-7f1000200000 r-xp 00000000 08:01 5678 /usr/lib/libc.so.6",
            b"DISPLAY=:1\x00LD_PRELOAD=/usr/lib/libproxychains4.so\x00",
            "LD_PRELOAD",
        ),
        (
            "7f1000000000-7f1000200000 r-xp 00000000 08:01 5678 /usr/lib/libc.so.6",
            b"DISPLAY=:1\x00LD_AUDIT=/tmp/audit.so\x00",
            "LD_AUDIT",
        ),
        (
            "7f1000000000-7f1000200000 r-xp 00000000 08:01 9999 /usr/lib/x86_64-linux-gnu/libproxychains.so.4",
            b"DISPLAY=:1\x00",
            "libproxychains",
        ),
        (
            "7f1000000000-7f1000200000 r-xp 00000000 08:01 9999 /tmp/frida-agent-64.so",
            b"DISPLAY=:1\x00",
            "frida-agent",
        ),
    ],
)
def test_inspect_atspi_proc_purity_rejects_injectors(
    maps_line: str, env_bytes: bytes, expected_substr: str
) -> None:
    mod = _load_inspect_atspi()
    report = mod.check_proc_purity(maps_line, env_bytes)
    assert report.is_pure is False
    assert any(expected_substr in v for v in report.violations)


def test_inspect_atspi_cli_and_synthetic_proc(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_inspect_atspi()

    pid_dir = tmp_path / "4242"
    pid_dir.mkdir()
    (pid_dir / "comm").write_text("wechat\n", encoding="utf-8")
    (pid_dir / "maps").write_text(
        "55e000000000-55e000100000 r-xp 00000000 08:01 1234 /opt/wechat/wechat\n",
        encoding="utf-8",
    )
    (pid_dir / "environ").write_bytes(b"DISPLAY=:1\x00HOME=/var/lib/wechat\x00")

    assert mod.find_wechat_pid(tmp_path) == 4242

    rc = mod.main(["--proc-root", str(tmp_path), "--check-purity"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "status=PURE" in out

    # Now inject LD_PRELOAD and confirm CLI returns exit code 1
    (pid_dir / "environ").write_bytes(b"DISPLAY=:1\x00LD_PRELOAD=/tmp/evil.so\x00")
    rc_bad = mod.main(["--pid", "4242", "--proc-root", str(tmp_path), "--check-purity"])
    assert rc_bad == 1


def test_inspect_atspi_tree_formatting_and_depth_truncation() -> None:
    mod = _load_inspect_atspi()
    tree: dict[str, Any] = {
        "role": "application",
        "name": "wechat",
        "states": ["active"],
        "children": [
            {
                "role": "frame",
                "name": "WeChat",
                "states": ["visible", "showing"],
                "extents": {"x": 0, "y": 0, "width": 1280, "height": 800},
                "children": [
                    {
                        "role": "label",
                        "name": "Alice",
                        "states": ["visible"],
                        "children": [],
                    }
                ],
            }
        ],
    }

    full_text = mod.format_atspi_tree(tree, max_depth=5)
    assert "[application] 'wechat'" in full_text
    assert "rect=(0,0,1280x800)" in full_text
    assert "[label] 'Alice'" in full_text

    truncated = mod.format_atspi_tree(tree, max_depth=1)
    assert "1 children truncated" in truncated
    assert "Alice" not in truncated


# ---------------------------------------------------------------------------
# 4. Real Cross-Service E2E Integration Tests
#    wechat_box (SQLCipherPool + DBWatcher + UIQueue + WeChatdServer)
#      <--> HTTP/SSE + Bearer Token + Shared Staging Volume <-->
#    tg_bridge (WeChatdClient + BridgeCore + Store)
# ---------------------------------------------------------------------------


def _e2e_msg_table(thread_id: str) -> str:
    import hashlib

    return f"Msg_{hashlib.md5(thread_id.encode('utf-8')).hexdigest()}"


def _make_e2e_png(width: int = 32, height: int = 32, color: tuple[int, int, int] = (40, 160, 220)) -> bytes:
    import io

    from PIL import Image

    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _build_e2e_atspi_tree(active_title: str, *, search_candidates: list[str] | None = None):
    from wechat_box.atspi_tree import AtspiNode

    children = [
        AtspiNode(role="push button", name="聊天", bounds=(10, 80, 40, 40)),
        AtspiNode(role="push button", name="通讯录", bounds=(10, 140, 40, 40)),
        AtspiNode(role="entry", name="搜索", bounds=(80, 20, 220, 32), states=frozenset({"visible", "editable"})),
        AtspiNode(role="label", name=active_title, text=active_title, bounds=(380, 22, 260, 30)),
        AtspiNode(role="push button", name="最小化", bounds=(1180, 10, 28, 28)),
        AtspiNode(role="push button", name="关闭", bounds=(1240, 10, 28, 28)),
        AtspiNode(
            role="text",
            name="输入消息",
            bounds=(380, 620, 820, 110),
            states=frozenset({"visible", "editable"}),
        ),
        AtspiNode(role="push button", name="发送(S)", bounds=(1150, 740, 80, 34)),
    ]
    if search_candidates:
        items = [
            AtspiNode(
                role="list item",
                name=cand,
                text=cand,
                bounds=(80, 90 + idx * 44, 220, 40),
                actions=["click"],
            )
            for idx, cand in enumerate(search_candidates)
        ]
        children.append(AtspiNode(role="list", name="搜索结果", bounds=(80, 56, 220, 240), children=items))
    return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=children)


class _E2EFakeAtspi:
    def __init__(self, active_title: str, *, switch_to_title: str | None = None) -> None:
        self.active_title = active_title
        self.switch_to_title = switch_to_title
        self.search_candidates: list[str] = [active_title]

    def get_wechat_root(self):
        return _build_e2e_atspi_tree(self.active_title, search_candidates=self.search_candidates)

    def click_node(self, node) -> bool:
        if self.switch_to_title is not None and node.role == "list item":
            self.active_title = self.switch_to_title
        return True


class _E2EFakeX11:
    def __init__(self, on_return=None) -> None:
        self.on_return = on_return
        self.events: list[tuple[str, Any]] = []
        self.clipboard_texts: list[str] = []
        self.clipboard_pngs: list[bytes] = []
        self.clipboard_files: list[list[Path]] = []
        self.keys_pressed: list[str] = []

    async def click(self, x: int, y: int, button: int = 1) -> None:
        self.events.append(("click", (x, y, button)))

    async def key_press(self, key: str) -> None:
        self.keys_pressed.append(key)
        self.events.append(("key", key))
        if key == "Return" and self.on_return is not None:
            self.on_return()

    async def hotkey(self, *keys: str) -> None:
        self.events.append(("hotkey", keys))

    async def type_text(self, text: str) -> None:
        self.events.append(("type", text))

    async def set_clipboard_text(self, text: str) -> None:
        self.clipboard_texts.append(text)
        self.events.append(("clip_text", text))

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        self.clipboard_pngs.append(png_bytes)
        self.events.append(("clip_png", len(png_bytes)))

    async def set_clipboard_files(self, paths: list[Path]) -> None:
        self.clipboard_files.append(list(paths))
        self.events.append(("clip_files", [p.name for p in paths]))

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        self.events.append(("mouse_down", (x, y, button)))

    async def mouse_up(self, *, button: int = 1) -> None:
        self.events.append(("mouse_up", button))

    async def key_down(self, key: str) -> None:
        self.events.append(("key_down", key))

    async def key_up(self, key: str) -> None:
        self.events.append(("key_up", key))

    async def capture_screen_png(self) -> bytes:
        return _make_e2e_png(128, 80, (12, 34, 56))


class _E2EFakeBot:
    def __init__(self) -> None:
        self._seq = 1000
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.deleted_messages: list[tuple[int, list[int]]] = []

    async def get_me(self):
        from types import SimpleNamespace

        return SimpleNamespace(id=777777, username="e2e_wxbridge_bot")

    async def send_message(self, chat_id: int, text: str, **kwargs: Any):
        from types import SimpleNamespace

        self._seq += 1
        self.sent_messages.append({"id": self._seq, "chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(id=self._seq)

    async def send_file(self, chat_id: int, file: Any, **kwargs: Any):
        from types import SimpleNamespace

        self._seq += 1
        self.sent_files.append({"id": self._seq, "chat_id": chat_id, "file": file, **kwargs})
        return SimpleNamespace(id=self._seq)

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs: Any):
        from types import SimpleNamespace

        self.edited_messages.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, **kwargs})
        return SimpleNamespace(id=msg_id)

    async def delete_messages(self, chat_id: int, msg_ids: list[int]) -> None:
        self.deleted_messages.append((int(chat_id), [int(m) for m in msg_ids]))


def _create_e2e_wcdb(tmp_path: Path) -> tuple[Path, Path, Path]:
    import sqlite3

    db_storage = tmp_path / "xwechat_files" / "wxid_me" / "db_storage"
    media_root = tmp_path / "xwechat_files" / "wxid_me" / "msg"
    (db_storage / "contact").mkdir(parents=True)
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "head_image").mkdir(parents=True)
    (media_root / "attach").mkdir(parents=True)

    c_conn = sqlite3.connect(db_storage / "contact" / "contact.db")
    c_conn.executescript(
        """
        CREATE TABLE contact (
            username TEXT PRIMARY KEY,
            alias TEXT,
            remark TEXT,
            nick_name TEXT,
            small_head_url TEXT,
            big_head_url TEXT
        );
        CREATE TABLE chatroom_member (
            room_id TEXT,
            wxid TEXT,
            nickname TEXT,
            display_name TEXT
        );
        """
    )
    c_conn.execute(
        "INSERT INTO contact VALUES (?, ?, ?, ?, ?, ?)",
        ("wxid_alice", "alice_alias", "Alice", "Alice Nick", "", ""),
    )
    c_conn.execute(
        "INSERT INTO contact VALUES (?, ?, ?, ?, ?, ?)",
        ("wxid_me", "me_alias", "", "我本尊", "", ""),
    )
    c_conn.commit()
    c_conn.close()

    msg_db = db_storage / "message" / "message_0.db"
    m_conn = sqlite3.connect(msg_db)
    t_alice = _e2e_msg_table("wxid_alice")
    m_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    m_conn.execute("INSERT INTO Name2Id VALUES ('wxid_alice')")
    m_conn.execute(
        f"""
        CREATE TABLE "{t_alice}" (
            local_id INTEGER PRIMARY KEY,
            server_id TEXT,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content BLOB,
            packed_info_data BLOB,
            source TEXT
        )
        """
    )
    # Seed 1 pre-existing message to also verify high-watermark skips history
    m_conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (1, "90001", 1, 1735000001, 0, "pre-existing-history", NULL, NULL)'
    )
    m_conn.commit()
    m_conn.close()

    return db_storage, media_root, msg_db


async def test_e2e_sse_incoming_message_revoked_and_media_range(tmp_path: Path) -> None:
    """Real E2E: DBWatcher -> WeChatdServer (SSE + Range media) -> WeChatdClient -> BridgeCore + Store."""
    import asyncio
    import sqlite3

    from tg_bridge.client import AuthRequiredError, WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    db_storage, media_root, msg_db = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-hex-0001"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.05,
        media_wait_timeout=0.5,
        bootstrap_from_zero=False,
    )
    atspi = _E2EFakeAtspi("Alice")
    x11 = _E2EFakeX11()
    ui_queue = UIQueue(
        atspi,
        x11,
        watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
        keepalive_interval=0.5,
    )

    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    store = Store(tmp_path / "bridge.db")
    store.link("wxid_alice", -1005550001, "Alice")
    bot = _E2EFakeBot()
    bad_client = WeChatdClient(base_url=base_url, token="wrong-token")
    client = WeChatdClient(base_url=base_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        wechatd_url=base_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
        album_window_sec=0.05,
    )
    core = BridgeCore(cfg, store, client, bot)

    received_events: list[dict[str, Any]] = []
    done_event = asyncio.Event()

    async def _consume_sse() -> None:
        async for ev in client.iter_events(after=0):
            received_events.append(ev)
            await core.handle_event(ev)
            if len(received_events) >= 3:
                done_event.set()
                break

    sse_task = asyncio.create_task(_consume_sse())

    try:
        # 1. Verify Bearer token enforcement & live status
        with pytest.raises(AuthRequiredError):
            await bad_client.status()

        st = await client.status()
        assert st["ok"] is True
        assert st["db_ready"] is True
        assert st["login_state"] == "online"
        # Verify DBWatcher auto-discovered self_wxid & self_nickname when initialized empty
        assert st["wxid"] == "wxid_me"
        assert st["nickname"] == "我本尊"

        # 2. Insert incoming text, V3-XOR encrypted .dat image, and revoke into real WCDB
        raw_png = _make_e2e_png(48, 32, (200, 60, 40))
        xor_key = 0x5A
        dat_md5 = "abcdef1234567890abcdef1234567890"
        dat_path = media_root / "attach" / f"{dat_md5}.dat"
        dat_path.write_bytes(bytes(b ^ xor_key for b in raw_png))

        t_alice = _e2e_msg_table("wxid_alice")
        conn = sqlite3.connect(msg_db)
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (2, "90002", 1, 1735000010, 0, "hello via real SSE", NULL, NULL)'
        )
        img_xml = f'<msg><img md5="{dat_md5}" length="{len(raw_png)}" /></msg>'
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (3, "90003", 3, 1735000011, 0, ?, NULL, NULL)',
            (img_xml,),
        )
        revoke_xml = (
            '<sysmsg type="revokemsg"><revokemsg>'
            '<newmsgid>90002</newmsgid><replacemsg>"Alice"撤回了一条消息</replacemsg>'
            "</revokemsg></sysmsg>"
        )
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (4, "90004", 10002, 1735000012, 0, ?, NULL, NULL)',
            (revoke_xml,),
        )
        conn.commit()
        conn.close()

        await asyncio.wait_for(done_event.wait(), timeout=5.0)
        await core.flush_album("wxid_alice")

        # 3. Verify SSE event types delivered end-to-end
        assert [e["type"] for e in received_events[:3]] == [
            "message.created",
            "message.created",
            "message.revoked",
        ]

        # 4. Verify Telegram received incoming text + revoke notice + decrypted image
        texts = [m["text"] for m in bot.sent_messages]
        assert any("hello via real SSE" in t for t in texts)
        assert any("撤回" in t for t in texts)
        assert len(bot.sent_files) == 1

        # 5. Verify GET /v1/media/{uid} full & Range 206 byte slicing over live HTTP
        img_uid = "wxid_alice:3"
        full_bytes, content_type = await client.download_media(img_uid, tier="full")
        assert full_bytes == raw_png
        assert content_type.startswith("image/")

        slice_bytes, _ = await client.download_media(img_uid, tier="full", byte_range=(0, 7))
        assert slice_bytes == b"\x89PNG\r\n\x1a\n"
    finally:
        sse_task.cancel()
        try:
            await sse_task
        except asyncio.CancelledError:
            pass
        await bad_client.close()
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()


async def test_e2e_outbound_text_media_db_confirm_and_self_echo_dedup(tmp_path: Path) -> None:
    """Real E2E: TG -> BridgeCore -> WeChatdClient -> WeChatdServer -> UIQueue -> DB confirm -> sent dedup."""
    import sqlite3

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    db_storage, media_root, msg_db = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-hex-0002"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.05,
        media_wait_timeout=0.5,
        bootstrap_from_zero=False,
    )

    next_outbound = {"local_id": 10, "svr_id": 88010}
    t_alice = _e2e_msg_table("wxid_alice")

    def _simulate_wechat_db_write() -> None:
        conn = sqlite3.connect(msg_db)
        cur_max = conn.execute(f'SELECT COALESCE(MAX(local_id), 0) FROM "{t_alice}"').fetchone()[0]
        lid = max(next_outbound["local_id"], int(cur_max) + 1)
        sid = str(next_outbound["svr_id"])
        next_outbound["local_id"] = lid + 1
        next_outbound["svr_id"] += 1
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (?, ?, 1, 1735000100, 1, "outbound-confirmed", NULL, NULL)',
            (lid, sid),
        )
        conn.commit()
        conn.close()

    atspi = _E2EFakeAtspi("Alice")
    x11 = _E2EFakeX11(on_return=_simulate_wechat_db_write)
    ui_queue = UIQueue(
        atspi,
        x11,
        watcher,
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=3.0,
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )

    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    store = Store(tmp_path / "bridge.db")
    tg_chat = -1005550002
    store.link("wxid_alice", tg_chat, "Alice")
    bot = _E2EFakeBot()
    client = WeChatdClient(base_url=base_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        wechatd_url=base_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
    )
    core = BridgeCore(cfg, store, client, bot)

    try:
        # 1. Outbound text via POST /v1/send/text -> DB is_sender=1 confirmation
        res_text = await core.handle_tg_outgoing(tg_chat=tg_chat, tg_msg_id=501, text="Hello from TG E2E")
        assert res_text is not None
        assert res_text["ok"] is True
        assert res_text["local_id"] == 10
        assert res_text["svr_id"] == "88010"
        assert store.is_sent("wxid_alice", "88010") is True
        assert "Hello from TG E2E" in x11.clipboard_texts

        # 2. Poll watcher for the newly inserted is_sender=1 row and feed to BridgeCore:
        #    MUST be deduplicated via `sent` table (zero self-echo back to TG!).
        await watcher.poll_once()
        events = watcher.get_events_after(0)
        assert any(e["data"].get("svr_id") == "88010" for e in events)
        for ev in events:
            await core.handle_event(ev)
        assert bot.sent_messages == [], f"Expected zero self-echo, got {bot.sent_messages}"

        # 3. Genuine mobile-sent is_sender=1 row (not in `sent`) MUST still sync to TG
        conn = sqlite3.connect(msg_db)
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (20, "99020", 1, 1735000120, 1, "sent from phone", NULL, NULL)'
        )
        conn.commit()
        conn.close()
        last_ev_id = events[-1]["id"]
        await watcher.poll_once()
        phone_events = watcher.get_events_after(last_ev_id)
        assert len(phone_events) == 1
        await core.handle_event(phone_events[0])
        assert any("sent from phone" in m["text"] for m in bot.sent_messages)

        # 4. Outbound image via POST /v1/send/media (shared staging_dir JSON) -> direct original file clipboard + DB confirm
        out_png = _make_e2e_png(24, 24, (10, 200, 120))
        res_media = await core.handle_tg_outgoing(
            tg_chat=tg_chat,
            tg_msg_id=502,
            media_kind="photo",
            media_bytes=out_png,
            media_filename="e2e.png",
        )
        assert res_media is not None
        assert res_media["ok"] is True
        assert res_media["svr_id"] == "88011"
        assert store.is_sent("wxid_alice", "88011") is True
        assert len(x11.clipboard_pngs) == 0
        assert x11.clipboard_files[-1][0].name == "e2e.png"
        assert list(staging_dir.iterdir()) == []

        # 5. Outbound Chinese document filename via shared staging_dir preserves exact basename & leaves staging empty
        res_doc = await core.handle_tg_outgoing(
            tg_chat=tg_chat,
            tg_msg_id=503,
            media_kind="document",
            media_bytes=b"PK\x03\x04fake-xlsx-content",
            media_filename="2026财务报表.xlsx",
        )
        assert res_doc is not None
        assert res_doc["ok"] is True
        assert x11.clipboard_files[-1][0].name == "2026财务报表.xlsx"
        assert list(staging_dir.iterdir()) == []

        # 6. Outbound Chinese document filename via multipart fallback also preserves exact basename & cleans staging
        multipart_client = WeChatdClient(base_url=base_url, token=token, staging_dir=None)
        try:
            res_mp = await multipart_client.send_media(
                "wxid_alice",
                "file",
                b"PK\x03\x04fake-xlsx-multipart",
                filename="2026财务报表.xlsx",
            )
            assert res_mp["ok"] is True
            assert x11.clipboard_files[-1][0].name == "2026财务报表.xlsx"
            assert list(staging_dir.iterdir()) == []
        finally:
            await multipart_client.close()
    finally:
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()


async def test_e2e_target_mismatch_refusal(tmp_path: Path) -> None:
    """Real E2E: Wrong active chat title aborts with 409 target_mismatch, zero paste/Return, and warns TG."""
    from tg_bridge.client import TargetMismatchError, WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    db_storage, media_root, _ = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-hex-0003"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.05,
        bootstrap_from_zero=False,
    )
    # Active window stays stuck on "Wrong Boss Group" even after search attempt!
    atspi = _E2EFakeAtspi("Wrong Boss Group", switch_to_title="Wrong Boss Group")
    x11 = _E2EFakeX11()
    ui_queue = UIQueue(
        atspi,
        x11,
        watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )

    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    store = Store(tmp_path / "bridge.db")
    tg_chat = -1005550003
    store.link("wxid_alice", tg_chat, "Alice")
    bot = _E2EFakeBot()
    client = WeChatdClient(base_url=base_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        wechatd_url=base_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
    )
    core = BridgeCore(cfg, store, client, bot)

    try:
        # 1. Direct WeChatdClient call raises TargetMismatchError (HTTP 409)
        with pytest.raises(TargetMismatchError) as exc_info:
            await client.send_text("wxid_alice", "TOP SECRET DO NOT LEAK")
        assert exc_info.value.status_code == 409
        assert "TOP SECRET DO NOT LEAK" not in x11.clipboard_texts
        assert "Escape" in x11.keys_pressed

        # 2. Via BridgeCore: catches TargetMismatchError, sends safety alert to TG, never records `sent`
        x11.clipboard_texts.clear()
        x11.keys_pressed.clear()
        res = await core.handle_tg_outgoing(tg_chat=tg_chat, tg_msg_id=601, text="ANOTHER SECRET")
        assert res is None
        assert "ANOTHER SECRET" not in x11.clipboard_texts
        assert "Escape" in x11.keys_pressed
        assert len(bot.sent_messages) == 1
        assert "防发错群校验未通过" in bot.sent_messages[0]["text"]
    finally:
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()


async def test_e2e_outbound_native_voice_bar_and_echo_dedup(tmp_path: Path) -> None:
    """Real E2E: TG short OGG voice -> padded 1.2s WAV -> /v1/send/voice -> hold-to-talk -> WCDB type=34 confirm -> zero echo."""
    import io
    import sqlite3
    import wave
    from unittest.mock import AsyncMock, patch

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.atspi_tree import AtspiNode
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    db_storage, media_root, msg_db = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-voice"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.05,
        media_wait_timeout=0.2,
        bootstrap_from_zero=False,
    )

    t_alice = _e2e_msg_table("wxid_alice")
    played_durations: list[float] = []

    class _E2EVoiceAtspi(_E2EFakeAtspi):
        def get_wechat_root(self):
            root = super().get_wechat_root()
            root.children.append(AtspiNode(role="push button", name="按住说话", bounds=(1090, 740, 48, 34)))
            return root

    atspi = _E2EVoiceAtspi("Alice")
    x11 = _E2EFakeX11()

    class _E2EAudioPlayer:
        async def play_wav(self, wav_path: Path) -> None:
            with wave.open(str(wav_path), "rb") as wf:
                dur = wf.getnframes() / float(wf.getframerate())
            played_durations.append(dur)
            x11.events.append(("play_wav", round(dur, 2)))

            # When mouse_up fires next, WeChat writes outbound type=34 SILK voice row into WCDB!
            conn = sqlite3.connect(msg_db)
            voice_xml = '<msg><voicemsg voicelength="1200" length="3200" /></msg>'
            conn.execute(
                f'INSERT INTO "{t_alice}" VALUES (15, "98015", 34, 1735000200, 1, ?, NULL, NULL)',
                (voice_xml,),
            )
            conn.commit()
            conn.close()

    ui_queue = UIQueue(
        atspi,
        x11,
        watcher,
        audio_player=_E2EAudioPlayer(),
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=3.0,
        switch_settle_sec=0.0,
        voice_pre_roll_sec=0.0,
        voice_post_roll_sec=0.0,
    )
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )

    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    store = Store(tmp_path / "bridge.db")
    tg_chat = -1005550009
    store.link("wxid_alice", tg_chat, "Alice")
    bot = _E2EFakeBot()
    client = WeChatdClient(base_url=base_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        wechatd_url=base_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
        native_voice_out=True,
    )
    core = BridgeCore(cfg, store, client, bot)

    # Build a 0.5s raw WAV (simulating ffmpeg decode of a very short 0.5s OGG voice note)
    short_wav_buf = io.BytesIO()
    with wave.open(short_wav_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x15\x00" * 8000)

    try:
        with patch("tg_bridge.media._run_subprocess", new=AsyncMock(return_value=short_wav_buf.getvalue())):
            res = await core.handle_tg_outgoing(
                tg_chat=tg_chat,
                tg_msg_id=801,
                media_kind="voice",
                media_bytes=b"OggS_short_05s",
                voice_duration=0.5,
            )

        assert res is not None and res["ok"] is True
        assert res["svr_id"] == "98015"
        assert store.is_sent("wxid_alice", "98015") is True
        # Short 0.5s voice was padded to 1.2s before recording!
        assert len(played_durations) == 1 and played_durations[0] == pytest.approx(1.2, abs=0.02)
        # Strict hold-to-talk sequence: mouse_down -> play_wav -> mouse_up
        ops = [op for op, _ in x11.events]
        assert ops.index("mouse_down") < ops.index("play_wav") < ops.index("mouse_up")
        assert list(staging_dir.iterdir()) == []

        # Poll watcher for the outbound type=34 row -> must be deduplicated via `sent` (zero self-echo!)
        await watcher.poll_once()
        for ev in watcher.get_events_after(0):
            await core.handle_event(ev)
        assert bot.sent_messages == []
        assert bot.sent_files == []
    finally:
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()


async def test_e2e_manual_1v1_transfer_claim_closed_loop(tmp_path: Path) -> None:
    """Real E2E: WCDB 49/2000 -> TG inline button -> handle_pay_callback -> /v1/pay/claim -> UI click -> paysubtype=3 confirm -> TG card edited."""
    import sqlite3

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.atspi_tree import AtspiNode
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    db_storage, media_root, msg_db = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-pay"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.05,
        bootstrap_from_zero=False,
    )
    t_alice = _e2e_msg_table("wxid_alice")

    class _PayAtspi(_E2EFakeAtspi):
        def __init__(self) -> None:
            super().__init__("Alice")
            self.modal_open = False

        def get_wechat_root(self):
            root = super().get_wechat_root()
            root.children.append(AtspiNode(role="panel", name="￥128.00 待你收款", bounds=(410, 420, 230, 82)))
            if self.modal_open:
                root.children.append(
                    AtspiNode(
                        role="dialog",
                        name="转账详情",
                        children=[AtspiNode(role="push button", name="确认收款", bounds=(580, 510, 120, 38))],
                    )
                )
            return root

        def click_node(self, node) -> bool:
            return False  # Force X11 coordinate clicks so we trace both clicks end-to-end!

    atspi = _PayAtspi()
    x11 = _E2EFakeX11()

    orig_click = x11.click

    orig_key_press = x11.key_press

    async def _pay_key_press(key: str) -> None:
        await orig_key_press(key)
        if key == "Escape":
            atspi.modal_open = False

    x11.key_press = _pay_key_press  # type: ignore[method-assign]

    async def _pay_click(x: int, y: int, button: int = 1, clicks: int = 1) -> None:
        await orig_click(x, y, button)
        if (x, y) == (525, 461):
            atspi.modal_open = True
        elif (x, y) == (640, 529):
            # In WeChat 4.x, clicking '确认收款' transitions the modal to receipt view until Escape closes it
            conn = sqlite3.connect(msg_db)
            receipt_xml = (
                "<msg><appmsg><type>2000</type><wcpayinfo><paysubtype>3</paysubtype>"
                "<feedesc>￥128.00</feedesc></wcpayinfo></appmsg></msg>"
            )
            conn.execute(
                f'INSERT INTO "{t_alice}" VALUES (31, "98031", 49, 1735000310, 1, ?, NULL, NULL)',
                (receipt_xml,),
            )
            conn.commit()
            conn.close()

    x11.click = _pay_click  # type: ignore[method-assign]

    ui_queue = UIQueue(
        atspi,
        x11,
        watcher,
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=3.0,
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )

    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    tg_chat = -1005550010
    store.link("wxid_alice", tg_chat, "Alice")
    bot = _E2EFakeBot()
    client = WeChatdClient(base_url=base_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        wechatd_url=base_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
    )
    core = BridgeCore(cfg, store, client, bot)

    try:
        # 1. Incoming 1v1 pending transfer lands in WCDB -> DBWatcher -> BridgeCore delivers TG card + inline button
        conn = sqlite3.connect(msg_db)
        in_xml = (
            "<msg><appmsg><type>2000</type><wcpayinfo><paysubtype>1</paysubtype>"
            "<feedesc>￥128.00</feedesc><pay_memo>项目尾款</pay_memo></wcpayinfo></appmsg></msg>"
        )
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (30, "98030", 49, 1735000300, 0, ?, NULL, NULL)',
            (in_xml,),
        )
        conn.commit()
        conn.close()

        await watcher.poll_once()
        for ev in watcher.get_events_after(0):
            await core.handle_event(ev)

        assert len(bot.sent_messages) == 1
        card_msg = bot.sent_messages[0]
        assert card_msg.get("buttons") is not None
        card_btn = card_msg["buttons"][0][0]
        cb_data = (getattr(card_btn, "data", None) or card_btn.type.data).decode("utf-8")

        # 2. Owner taps `[💸 确认收款]` in Telegram -> UI clicks bubble & modal button -> DB confirms paysubtype=3 -> TG card updated
        cb_res = await core.handle_pay_callback(
            cb_data,
            sender_id=42,
            chat_id=tg_chat,
            msg_id=card_msg["id"],
        )
        assert cb_res["status"] == "claimed"
        assert len(bot.edited_messages) == 1
        assert "✅" in bot.edited_messages[0]["text"]
        assert "128.00" in bot.edited_messages[0]["text"]
        assert bot.edited_messages[0].get("buttons") is None
        assert "Escape" in x11.keys_pressed
    finally:
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()


async def test_e2e_mobile_self_sent_and_tg_delete_remote_revoke_closed_loop(tmp_path: Path) -> None:
    """Real E2E: Mobile-WeChat-sent message -> synced to TG -> deleted in TG -> right-clicks bubble & revokes in WCDB."""
    import asyncio
    import sqlite3
    import time

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.atspi_tree import AtspiNode
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    db_storage, media_root, msg_db = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-hex-0006"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.05,
        bootstrap_from_zero=False,
    )
    await watcher.poll_once()

    class _RevokeAtspi(_E2EFakeAtspi):
        def __init__(self) -> None:
            super().__init__("Alice")
            self.menu_open = False

        def get_wechat_root(self):
            root = super().get_wechat_root()
            root.children.append(AtspiNode(role="panel", name="手机端误发消息", bounds=(920, 440, 210, 44)))
            if self.menu_open:
                root.children.append(
                    AtspiNode(
                        role="popup menu",
                        name="",
                        children=[
                            AtspiNode(role="menu item", name="复制", bounds=(960, 430, 90, 28)),
                            AtspiNode(role="menu item", name="撤回", bounds=(960, 460, 90, 28)),
                        ],
                    )
                )
            return root

        def click_node(self, node) -> bool:
            return False

    atspi = _RevokeAtspi()
    x11 = _E2EFakeX11()
    t_alice = _e2e_msg_table("wxid_alice")

    orig_click = x11.click

    async def _revoke_click(x: int, y: int, button: int = 1, clicks: int = 1) -> None:
        await orig_click(x, y, button)
        # Step 1: right-clicking self-sent bubble at (1025, 462) opens WeChat context menu
        if button == 3 and (x, y) == (1025, 462):
            atspi.menu_open = True
        # Step 2: left-clicking "撤回" at (1005, 474) mutates row 40 in WCDB to 10000 "你撤回了一条消息"
        elif button == 1 and (x, y) == (1005, 474):
            atspi.menu_open = False
            conn = sqlite3.connect(msg_db)
            conn.execute(
                f'UPDATE "{t_alice}" SET local_type = 10000, message_content = "你撤回了一条消息" WHERE local_id = 40'
            )
            conn.commit()
            conn.close()

    x11.click = _revoke_click  # type: ignore[method-assign]

    ui_queue = UIQueue(
        atspi,
        x11,
        watcher,
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=3.0,
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )

    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    tg_chat = -1005550099999
    store.link("wxid_alice", tg_chat, "Alice")
    bot = _E2EFakeBot()
    client = WeChatdClient(base_url=base_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        wechatd_url=base_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
        recall_notice_ttl_sec=0.01,
    )
    core = BridgeCore(cfg, store, client, bot)

    try:
        # 1. User sends a message on mobile WeChat -> WCDB row (is_sender=1) -> forwarded to Telegram
        now_ts = int(time.time())
        conn = sqlite3.connect(msg_db)
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (40, "99040", 1, ?, 1, "手机端误发消息", NULL, NULL)',
            (now_ts,),
        )
        conn.commit()
        conn.close()

        await watcher.poll_once()
        for ev in watcher.get_events_after(0):
            await core.handle_event(ev)

        assert len(bot.sent_messages) == 1
        bridged_tg_msg = bot.sent_messages[0]
        assert "手机端误发消息" in bridged_tg_msg["text"]

        # 2. User deletes that bridged message in Telegram -> triggers auto-revoke on WeChat!
        await core.handle_tg_delete([bridged_tg_msg["id"]], chat_id=tg_chat)
        assert ("click", (1025, 462, 3)) in x11.events
        assert ("click", (1005, 474, 1)) in x11.events
        assert "↩️ 已从微信撤回" in bot.sent_messages[-1]["text"]
        notice_id = bot.sent_messages[-1]["id"]
        await asyncio.sleep(0.05)
        flat_deleted = [mid for _cid, mids in bot.deleted_messages for mid in mids]
        assert notice_id in flat_deleted
    finally:
        await core.stop()
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()


async def test_e2e_auto_relogin_and_tg_album_batch_closed_loop(tmp_path: Path) -> None:
    """Real cross-service E2E over HTTP/SSE + shared staging + SQLite WCDB:
    1. Outbound 3-item Telegram `grouped_id` album + caption -> single `/v1/send/media_batch` ->
       multi-file clipboard paste -> 4 WCDB `is_sender=1` rows -> per-item mapping & zero SSE echo!
    2. WeChat drops to signed-out dialog ('已在手机上退出微信' + [确定]) -> SSE `auth.changed` ->
       delayed silent `auto_relogin` dismisses [确定], clicks [进入微信], verifies online & persists cooldown!
    """
    import asyncio
    import sqlite3
    import time

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.atspi_tree import AtspiNode
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    db_storage, media_root, msg_db = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-hex-0007"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.03,
        bootstrap_from_zero=False,
    )
    await watcher.poll_once()

    class _DynamicAtspi(_E2EFakeAtspi):
        def __init__(self) -> None:
            super().__init__("Alice")
            self.mode = "online"  # online | signed_out_modal | relogin_card

        def get_wechat_root(self):
            if self.mode == "online":
                return super().get_wechat_root()
            if self.mode == "signed_out_modal":
                root = super().get_wechat_root()
                root.children.append(
                    AtspiNode(
                        role="dialog",
                        name="提示",
                        bounds=(440, 260, 400, 200),
                        children=[
                            AtspiNode(role="label", name="已在手机上退出微信", bounds=(460, 300, 360, 40)),
                            AtspiNode(role="push button", name="确定", bounds=(590, 400, 100, 36), actions=["click"]),
                        ],
                    )
                )
                return root
            return AtspiNode(
                role="application",
                name="wechat",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(role="label", name="微信登录", bounds=(540, 160, 200, 32)),
                    AtspiNode(role="push button", name="进入微信", bounds=(520, 460, 240, 44), actions=["click"]),
                ],
            )

        def click_node(self, node) -> bool:
            txt = node.display_text
            if txt == "确定" and self.mode == "signed_out_modal":
                self.mode = "relogin_card"
                return True
            if txt == "进入微信" and self.mode == "relogin_card":
                self.mode = "online"
                return True
            return super().click_node(node)

    atspi = _DynamicAtspi()
    t_alice = _e2e_msg_table("wxid_alice")
    next_local_id = 50

    x11 = _E2EFakeX11()

    def _on_return() -> None:
        nonlocal next_local_id
        now_ts = int(time.time())
        conn = sqlite3.connect(msg_db)
        # If the most recent clipboard action was `clip_files`, insert N outbound media rows; if `clip_text`, 1 text row!
        clip_ev = next((ev for ev in reversed(x11.events) if ev[0] in ("clip_files", "clip_text")), None)
        if clip_ev and clip_ev[0] == "clip_files":
            for fname in clip_ev[1]:
                next_local_id += 1
                ltype = 43 if str(fname).endswith(".mp4") else 3
                conn.execute(
                    f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, 1, "<msg/>", NULL, NULL)',
                    (next_local_id, f"99{next_local_id}", ltype, now_ts),
                )
        elif clip_ev and clip_ev[0] == "clip_text":
            next_local_id += 1
            conn.execute(
                f'INSERT INTO "{t_alice}" VALUES (?, ?, 1, ?, 1, ?, NULL, NULL)',
                (next_local_id, f"99{next_local_id}", now_ts, str(clip_ev[1])),
            )
        conn.commit()
        conn.close()

    x11.on_return = _on_return

    ui_queue = UIQueue(
        atspi,
        x11,
        watcher,
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=3.0,
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )

    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    tg_chat = -1005550088888
    store.link("wxid_alice", tg_chat, "Alice")
    bot = _E2EFakeBot()
    client = WeChatdClient(base_url=base_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        wechatd_url=base_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
        tg_album_window_sec=0.05,
        auto_relogin=True,
        auto_relogin_delay_min_sec=0.03,
        auto_relogin_delay_max_sec=0.05,
        auto_relogin_timeout_sec=2.0,
    )
    core = BridgeCore(cfg, store, client, bot)
    sse_task = asyncio.create_task(core.run_sse_loop())

    try:
        # Part 1: Send a 3-item Telegram album (2 photos + 1 video + caption) -> single multi-file clipboard paste!
        await asyncio.gather(
            core.handle_tg_outgoing(
                tg_chat=tg_chat,
                tg_msg_id=501,
                grouped_id="e2e_alb_1",
                text="E2E相册附言",
                media_kind="photo",
                media_bytes=_make_e2e_png(16, 16, (200, 10, 10)),
                media_filename="one.jpg",
            ),
            core.handle_tg_outgoing(
                tg_chat=tg_chat,
                tg_msg_id=502,
                grouped_id="e2e_alb_1",
                media_kind="photo",
                media_bytes=_make_e2e_png(16, 16, (10, 200, 10)),
                media_filename="two.jpg",
            ),
            core.handle_tg_outgoing(
                tg_chat=tg_chat,
                tg_msg_id=503,
                grouped_id="e2e_alb_1",
                media_kind="video",
                media_bytes=b"fake-video-payload",
                media_filename="three.mp4",
            ),
        )
        await asyncio.sleep(0.25)
        await watcher.poll_once()
        await asyncio.sleep(0.1)

        assert len(x11.clipboard_files) == 1
        assert [p.name for p in x11.clipboard_files[0]] == ["one.jpg", "two.jpg", "three.mp4"]
        assert store.wx_entry_for_tg(tg_chat, 501, side="user") == ("wxid_alice", "wxid_alice:51", "9951")
        assert store.wx_entry_for_tg(tg_chat, 502, side="user") == ("wxid_alice", "wxid_alice:52", "9952")
        assert store.wx_entry_for_tg(tg_chat, 503, side="user") == ("wxid_alice", "wxid_alice:53", "9953")
        # Zero self-sent echoes bounced back to Telegram!
        assert bot.sent_messages == []
        assert bot.sent_files == []

        # Part 2: Live SSE `auth.changed` online -> signed_out_modal -> auto_relogin clicks [确定] + [进入微信] -> online!
        watcher.emit_event("auth.changed", {"login_state": "online", "wxid": "wxid_me", "nickname": "E2E主人"})
        await asyncio.sleep(0.08)
        bot.sent_messages.clear()

        atspi.mode = "signed_out_modal"
        watcher.emit_event(
            "auth.changed",
            {"login_state": "qr_ready", "wxid": "wxid_me", "logout_reason": "signed_out"},
        )
        await asyncio.sleep(0.25)

        assert atspi.mode == "online"
        assert any("自动尝试重新登录一次" in m["text"] for m in bot.sent_messages)
        assert any("自动重新登录并恢复在线" in m["text"] for m in bot.sent_messages)
        assert store.get("auto_relogin_last_ts") is not None
    finally:
        import contextlib

        await core.stop()
        sse_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sse_task
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()


async def test_e2e_incoming_voice_cf_whisper_manual_and_auto_closed_loop(tmp_path: Path) -> None:
    """Real cross-service E2E over live HTTP/SSE + SQLite WCDB + Cloudflare Workers AI Whisper:
    1. Incoming `local_type=34` voice row + `.silk` file -> live SSE `message.created` ->
       `BridgeCore` downloads `/v1/media/wxid_alice:60`, transcodes to Opus, and delivers TG voice note with `[📝 转文字]`.
    2. Owner clicks `[📝 转文字]` -> downloads `/v1/media/wxid_alice:60`, POSTs Base64 audio to
       `https://api.cloudflare.com/client/v4/accounts/<id>/ai/run/@cf/openai/whisper-large-v3-turbo` with ZERO X11 clicks,
       edits TG voice caption in-place & clears button!
    3. With `voice_stt_auto="non_muted"`, a second incoming voice row (`local_id=70`) auto-transcribes via
       Cloudflare Workers AI directly from the already-transcoded Opus bytes with ZERO X11 clicks or window switches!
    """
    import asyncio
    import base64
    import contextlib
    import json
    import sqlite3
    from unittest.mock import patch

    import httpx

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import VOICE_STT_CALLBACK_PREFIX, BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    def _pb_varint(val: int) -> bytes:
        out = bytearray()
        v = int(val)
        while True:
            b = v & 0x7F
            v >>= 7
            if v:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
        return bytes(out)

    def _pb_bytes(fnum: int, payload: bytes) -> bytes:
        return _pb_varint((fnum << 3) | 2) + _pb_varint(len(payload)) + payload

    db_storage, media_root, msg_db = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-hex-cfstt"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.02,
        media_wait_timeout=0.2,
        bootstrap_from_zero=False,
    )
    await watcher.poll_once()

    atspi = _E2EFakeAtspi("Alice")
    x11 = _E2EFakeX11()
    t_alice = _e2e_msg_table("wxid_alice")

    ui_queue = UIQueue(
        atspi,
        x11,
        watcher,
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=3.0,
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )

    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    cf_calls: list[dict[str, Any]] = []
    cf_reply_texts = ["跨服务 Cloudflare Whisper 手动转写验证通过！", "收到语音自动通过 CF Whisper 转写成功！"]

    def _cf_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        cf_calls.append({"url": str(req.url), "auth": req.headers.get("authorization"), "body": body})
        text = cf_reply_texts.pop(0) if cf_reply_texts else "ok"
        return httpx.Response(200, json={"success": True, "errors": [], "result": {"text": text}})

    cf_http = httpx.AsyncClient(transport=httpx.MockTransport(_cf_handler))

    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    tg_chat = -1005550077777
    store.link("wxid_alice", tg_chat, "Alice")
    bot = _E2EFakeBot()
    client = WeChatdClient(base_url=base_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        wechatd_url=base_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
        voice_stt_auto="off",
        cf_account_id="cf_e2e_account",
        cf_api_token="cf_e2e_token",
    )
    core = BridgeCore(cfg, store, client, bot, link_http_client=cf_http)

    async def _fake_silk_to_opus(raw: bytes, **_kw: Any) -> tuple[bytes, float]:
        assert raw.startswith(b"\x02#!SILK_V3_")
        return b"OggS-fake-opus-e2e", 6.0

    sse_task: asyncio.Task[Any] | None = None
    try:
        with (
            patch("tg_bridge.core.silk_to_opus", side_effect=_fake_silk_to_opus),
            patch("tg_bridge.whisper.silk_to_opus", side_effect=_fake_silk_to_opus),
        ):
            sse_task = asyncio.create_task(core.run_sse_loop())

            # 1. Manual click mode: land `.silk` file + insert `local_type=34` row -> delivered with `[📝 转文字]`
            silk_file = media_root / "voice_99060.silk"
            silk_file.write_bytes(b"\x02#!SILK_V3_FAKE_AUDIO")
            conn = sqlite3.connect(msg_db)
            conn.execute(
                f'INSERT INTO "{t_alice}" VALUES (60, "99060", 34, 1735000600, 0, ?, ?, NULL)',
                ('<msg><voicemsg voicelength="6000" length="21" /></msg>', _pb_bytes(1, b"voice_99060.silk")),
            )
            conn.commit()
            conn.close()

            for _ in range(40):
                if bot.sent_files:
                    break
                await asyncio.sleep(0.03)

            assert len(bot.sent_files) == 1
            voice_msg = bot.sent_files[0]
            btn = voice_msg["buttons"][0][0]
            cb_str = (getattr(btn, "data", None) or btn.type.data).decode("utf-8")
            assert cb_str == f"{VOICE_STT_CALLBACK_PREFIX}run"

            cb_res = await core.handle_voice_stt_callback(
                cb_str,
                sender_id=42,
                chat_id=tg_chat,
                msg_id=voice_msg["id"],
            )
            assert cb_res["status"] == "done"
            assert x11.events == []
            assert len(cf_calls) == 1
            assert (
                cf_calls[0]["url"]
                == "https://api.cloudflare.com/client/v4/accounts/cf_e2e_account/ai/run/@cf/openai/whisper-large-v3-turbo"
            )
            assert cf_calls[0]["auth"] == "Bearer cf_e2e_token"
            assert base64.b64decode(cf_calls[0]["body"]["audio"]) == b"OggS-fake-opus-e2e"
            assert bot.edited_messages[-1]["text"] == "<blockquote>📝 跨服务 Cloudflare Whisper 手动转写验证通过！</blockquote>"
            assert bot.edited_messages[-1].get("buttons") is None

            # 2. Auto-STT mode (`non_muted`): second voice auto-transcribes without any user button click or X11 event
            cfg.voice_stt_auto = "non_muted"
            silk_file2 = media_root / "voice_99070.silk"
            silk_file2.write_bytes(b"\x02#!SILK_V3_AUTO_AUDIO")
            conn2 = sqlite3.connect(msg_db)
            conn2.execute(
                f'INSERT INTO "{t_alice}" VALUES (70, "99070", 34, 1735000700, 0, ?, ?, NULL)',
                ('<msg><voicemsg voicelength="5000" length="21" /></msg>', _pb_bytes(1, b"voice_99070.silk")),
            )
            conn2.commit()
            conn2.close()

            for _ in range(80):
                if bot.edited_messages and "收到语音自动通过 CF Whisper 转写成功" in bot.edited_messages[-1]["text"]:
                    break
                await asyncio.sleep(0.03)

            assert len(bot.sent_files) == 2
            assert len(cf_calls) == 2
            assert x11.events == []
            assert bot.edited_messages[-1]["text"] == "<blockquote>📝 收到语音自动通过 CF Whisper 转写成功！</blockquote>"
            assert bot.edited_messages[-1].get("buttons") is None
    finally:
        await core.stop()
        if sse_task is not None:
            sse_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sse_task
        await cf_http.aclose()
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()
        pool.close()


async def test_e2e_tg_native_forward_auto_index_card_restore_and_multi_merge_closed_loop(tmp_path: Path) -> None:
    """Real cross-service E2E over live HTTP/SSE + SQLite WCDB:
    1. Incoming WeChat `49/5` share link (delivered to TG as an 800px Pillow PNG card), text, and `.dat` encrypted
       image in `wxid_alice` are bridged over live SSE and automatically indexed into `Store.tg_fwd_index`!
    2. Owner multi-selects and natively Forwards all 3 bridged TG messages into `wxid_bob`'s TG group:
       - `ForwardAggregator` resolves all 3 back to `wxid_alice` via `tg_fwd_index`, queries live
         `GET /v1/messages/item` + `GET /v1/media/{uid}`, restores the real share URL (NEVER pasting the
         `link_card.png` screenshot!), merges text + link into ONE `📋 Alice的聊天记录（共 3 条）` message, and
         batch-pastes the decrypted original image once via `/v1/send/media_batch`!
       - Zero self-sent echoes bounce back to Telegram when `DBWatcher` polls the newly confirmed outbound rows!
    """
    import asyncio
    import contextlib
    import hashlib
    import re
    import sqlite3
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from telethon.tl import types

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    db_storage, media_root, msg_db = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-hex-0009"

    # Add destination contact `wxid_bob` ("Bob") into contact.db & Name2Id + Msg_<md5> table
    t_alice = _e2e_msg_table("wxid_alice")
    t_bob = "Msg_" + hashlib.md5(b"wxid_bob").hexdigest()
    cconn = sqlite3.connect(db_storage / "contact" / "contact.db")
    cconn.execute("INSERT INTO contact VALUES ('wxid_bob', 'bob_alias', 'Bob', 'Bob Nick', '', '')")
    cconn.commit()
    cconn.close()

    mconn = sqlite3.connect(msg_db)
    mconn.execute("INSERT INTO Name2Id VALUES ('wxid_bob')")
    mconn.execute(
        f'CREATE TABLE "{t_bob}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, '
        "create_time INTEGER, is_sender INTEGER, message_content BLOB, packed_info_data BLOB, source TEXT)"
    )
    mconn.commit()
    mconn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.03,
        media_wait_timeout=0.2,
        bootstrap_from_zero=False,
    )
    await watcher.poll_once()

    atspi = _E2EFakeAtspi("Bob")
    x11 = _E2EFakeX11()
    next_bob_lid = 10

    def _on_return_bob() -> None:
        nonlocal next_bob_lid
        c = sqlite3.connect(msg_db)
        clip_ev = next((ev for ev in reversed(x11.events) if ev[0] in ("clip_files", "clip_text")), None)
        if clip_ev and clip_ev[0] == "clip_files":
            for _ in clip_ev[1]:
                next_bob_lid += 1
                c.execute(
                    f'INSERT INTO "{t_bob}" VALUES (?, ?, 3, 1735030500, 1, "<msg/>", NULL, NULL)',
                    (next_bob_lid, f"97{next_bob_lid}"),
                )
        elif clip_ev and clip_ev[0] == "clip_text":
            if str(clip_ev[1]) in {"alice_alias", "Alice", "Alice Nick"}:
                return
            next_bob_lid += 1
            c.execute(
                f'INSERT INTO "{t_bob}" VALUES (?, ?, 1, 1735030501, 1, ?, NULL, NULL)',
                (next_bob_lid, f"97{next_bob_lid}", str(clip_ev[1])),
            )
        c.commit()
        c.close()

    x11.on_return = _on_return_bob

    ui_queue = UIQueue(
        atspi,
        x11,
        watcher,
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=3.0,
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )
    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    class _TelethonLikeBot(_E2EFakeBot):
        def __init__(self) -> None:
            super().__init__()
            self._ts = 1735030100

        async def send_message(self, chat_id: int, text: str, **kwargs: Any):
            self._seq += 1
            self._ts += 10
            plain = re.sub(r"<[^>]+>", "", text)
            dt = datetime.fromtimestamp(self._ts, tz=UTC)
            obj = SimpleNamespace(id=self._seq, date=dt, message=plain, media=None)
            self.sent_messages.append({"id": self._seq, "chat_id": chat_id, "text": text, "obj": obj, **kwargs})
            return obj

        async def send_file(self, chat_id: int, file: Any, **kwargs: Any):
            self._seq += 1
            self._ts += 10
            cap = str(kwargs.get("caption") or "")
            plain = re.sub(r"<[^>]+>", "", cap)
            dt = datetime.fromtimestamp(self._ts, tz=UTC)
            media = types.MessageMediaPhoto(photo=SimpleNamespace(id=800000 + self._seq))
            obj = SimpleNamespace(id=self._seq, date=dt, message=plain, media=media)
            self.sent_files.append({"id": self._seq, "chat_id": chat_id, "file": file, "obj": obj, **kwargs})
            return obj

    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    alice_tg_chat = -1005550066001
    bob_tg_chat = -1005550066002
    store.link("wxid_alice", alice_tg_chat, "Alice")
    store.link("wxid_bob", bob_tg_chat, "Bob")
    bot = _TelethonLikeBot()
    client = WeChatdClient(base_url=base_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        wechatd_url=base_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
        album_window_sec=0.0,
        render_image_cards=True,
        tg_forward_window_sec=0.05,
    )
    core = BridgeCore(cfg, store, client, bot)
    sse_task = asyncio.create_task(core.run_sse_loop())

    try:
        # 1. Insert 3 incoming messages from Alice in WCDB: 49/5 link card, plain text, and XOR .dat encrypted PNG
        orig_png = _make_e2e_png(24, 24, (30, 160, 230))
        img_md5 = "aabbccddeeff00112233445566778899"
        (media_root / f"{img_md5}.dat").write_bytes(bytes(b ^ 0x5A for b in orig_png))

        link_xml = (
            "<msg><appmsg><title>深入理解零注入</title><des>纯用户态架构</des><type>5</type>"
            "<url>https://mp.weixin.qq.com/s/e2e_zero</url></appmsg></msg>"
        )
        c_in = sqlite3.connect(msg_db)
        c_in.execute(
            f'INSERT INTO "{t_alice}" VALUES (20, "96020", 49, 1735030020, 0, ?, NULL, NULL)',
            (link_xml,),
        )
        c_in.execute(
            f'INSERT INTO "{t_alice}" VALUES (21, "96021", 1, 1735030025, 0, "配合下面这张架构图一起看", NULL, NULL)'
        )
        c_in.execute(
            f'INSERT INTO "{t_alice}" VALUES (22, "96022", 3, 1735030030, 0, ?, NULL, NULL)',
            (f'<msg><img md5="{img_md5}" length="{len(orig_png)}" /></msg>',),
        )
        c_in.commit()
        c_in.close()

        for _ in range(40):
            if len(bot.sent_files) >= 2 and len(bot.sent_messages) >= 1:
                break
            await asyncio.sleep(0.04)

        assert len(bot.sent_files) == 2  # [0] = link_card.png, [1] = decrypted photo
        assert len(bot.sent_messages) == 1
        card_tg_obj = bot.sent_files[0]["obj"]
        txt_tg_obj = bot.sent_messages[0]["obj"]
        img_tg_obj = bot.sent_files[1]["obj"]

        # 2. Simulate owner selecting all 3 messages in Alice's TG chat and natively Forwarding them to Bob's TG chat!
        def _fwd_wrap(new_id: int, src_obj: Any, *, has_photo: bool) -> Any:
            fwd_hdr = SimpleNamespace(
                date=src_obj.date,
                from_id=types.PeerUser(777777),  # _E2EFakeBot.get_me().id
                from_name=None,
                saved_from_peer=None,
                saved_from_msg_id=None,
                channel_post=None,
            )
            msg_ns = SimpleNamespace(
                id=new_id,
                action=None,
                sender_id=42,
                raw_text=src_obj.message,
                message=src_obj.message,
                fwd_from=fwd_hdr,
                reply_to=None,
                grouped_id=None,
                geo=None,
                voice=None,
                sticker=None,
                photo=getattr(src_obj.media, "photo", None) if has_photo else None,
                video=None,
                document=None,
                media=src_obj.media,
            )
            return SimpleNamespace(chat_id=bob_tg_chat, sender_id=42, is_private=False, message=msg_ns)

        await core.handle_telethon_outgoing_event(_fwd_wrap(701, card_tg_obj, has_photo=True))
        await core.handle_telethon_outgoing_event(_fwd_wrap(702, txt_tg_obj, has_photo=False))
        await core.handle_telethon_outgoing_event(_fwd_wrap(703, img_tg_obj, has_photo=True))

        await core.flush_tg_forwards(bob_tg_chat, 0)
        await watcher.poll_once()
        await asyncio.sleep(0.08)

        # Verify: native forward cleanly fell back when source chat wasn't openable in fake E2E UI,
        # sending ONE merged text (`Alice的聊天记录（共 3 条）`, no tofu emoji) + ONE normalized image paste!
        assert len(x11.clipboard_texts) >= 1
        pasted_text = x11.clipboard_texts[-1]
        assert "Alice的聊天记录（共 3 条）" in pasted_text
        assert "📋" not in pasted_text
        assert "https://mp.weixin.qq.com/s/e2e_zero" in pasted_text
        assert "配合下面这张架构图一起看" in pasted_text
        assert "[图片 1]" in pasted_text

        assert len(x11.clipboard_files) == 1
        assert len(x11.clipboard_files[0]) == 1
        assert x11.clipboard_files[0][0].name == f"{img_md5}.png"

        # Verify zero self-sent echoes bounced back into Bob's Telegram chat!
        assert not any(m["chat_id"] == bob_tg_chat for m in bot.sent_messages)
        assert not any(f["chat_id"] == bob_tg_chat for f in bot.sent_files)
    finally:
        await core.stop()
        sse_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sse_task
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()
        pool.close()


async def test_e2e_chat_history_49_19_miniapp_avatars_remarks_and_rec_submedia_closed_loop(tmp_path: Path) -> None:
    """Real cross-service E2E over SQLite WCDB + head_image.db + Rec/.dat + WeChatdServer + BridgeCore + ReaderServer:
    1. An incoming `49/19` combined chat history arrives in `wxid_alice` with multi-day sub-messages, contact
       remarks, nested `49/19` record, XOR-encrypted `.dat` image under `attach/<md5>/2026-12/Rec/<local_id>/`,
       and MP4 video sub-item.
    2. `BridgeCore` delivers the Pillow summary card to Telegram with a signed `📜 查看聊天记录` button URL.
    3. Opening the signed `/history/{hid}?sig=...` URL on live `ReaderServer` authenticates `POST /history/{hid}/data`,
       resolves `head_image.db` avatar bytes, formats `昵称 (备注)` & multi-day date span, decrypts `.dat` sub-image
       on the fly, and streams HTTP `206 Partial Content` Range bytes for the sub-video!
    """
    import asyncio
    import contextlib
    import hashlib
    import html
    import sqlite3
    from urllib.parse import urlsplit

    import httpx

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.server import WeChatdServer
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    db_storage, media_root, msg_db = _create_e2e_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "e2e-secret-token-32bytes-hex-0010"
    xor_key = 0x42

    # Populate contact remark ("Alice Nick" -> remark "Alice") + head_image.db avatar for `wxid_alice`
    cconn = sqlite3.connect(db_storage / "contact" / "contact.db")
    cconn.execute("UPDATE contact SET nick_name='AliceChen', remark='阿丽' WHERE username='wxid_alice'")
    cconn.commit()
    cconn.close()

    (db_storage / "head_image").mkdir(parents=True, exist_ok=True)
    alice_avatar_png = _make_e2e_png(24, 24, (52, 179, 126))
    hconn = sqlite3.connect(db_storage / "head_image" / "head_image.db")
    hconn.execute("CREATE TABLE head_image (username TEXT PRIMARY KEY, image_buffer BLOB)")
    hconn.execute("INSERT INTO head_image VALUES ('wxid_alice', ?)", (alice_avatar_png,))
    hconn.commit()
    hconn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        dat_xor_key=xor_key,
        poll_interval=0.03,
        media_wait_timeout=0.2,
        bootstrap_from_zero=False,
    )
    await watcher.poll_once()

    atspi = _E2EFakeAtspi("阿丽")
    x11 = _E2EFakeX11()
    ui_queue = UIQueue(atspi, x11, watcher, jitter=JitterConfig(enabled=False))
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )
    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    wxd_url = f"http://127.0.0.1:{server.bound_port}"

    store = Store(tmp_path / "bridge_hist_e2e.db")
    store.owner = 42
    alice_tg_chat = -1007770011
    store.link("wxid_alice", alice_tg_chat, "阿丽")
    bot = _E2EFakeBot()
    client = WeChatdClient(base_url=wxd_url, token=token, staging_dir=staging_dir)
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="987654:ZYX_e2e_history_bot_token",
        wechatd_url=wxd_url,
        wechatd_token=token,
        wechatd_staging_dir=str(staging_dir),
        data_dir=tmp_path,
        web_app_url="https://reader.e2e.example.com",
        web_app_listen="127.0.0.1:0",
    )
    core = BridgeCore(cfg, store, client, bot)
    await core.reader.start()
    assert core.reader.bound_port is not None
    reader_base = f"http://127.0.0.1:{core.reader.bound_port}"
    sse_task = asyncio.create_task(core.run_sse_loop())

    try:
        alice_md5 = hashlib.md5(b"wxid_alice").hexdigest()
        rec_dir = media_root / "attach" / alice_md5 / "2026-12" / "Rec" / "88"
        rec_dir.mkdir(parents=True, exist_ok=True)
        raw_pic = _make_e2e_png(32, 20, (230, 85, 65))
        raw_mp4 = b"\x00\x00\x00\x18ftypmp42_e2e_history_video_bytes_stream_ok"
        (rec_dir / "e2e_img_01.dat").write_bytes(bytes(b ^ xor_key for b in raw_pic))
        (rec_dir / "e2e_vid_02.mp4").write_bytes(raw_mp4)

        inner_rec = html.escape(
            "<recordinfo><title>复盘聊天记录</title><datalist>"
            '<dataitem datatype="2" dataid="e2e_img_01">'
            "<sourcename>AliceChen</sourcename><sourcetime>2026-12-27 22:10</sourcetime>"
            "<srcMsgCreateTime>1798380600</srcMsgCreateTime>"
            "</dataitem>"
            '<dataitem datatype="4" dataid="e2e_vid_02">'
            "<sourcename>AliceChen</sourcename><sourcetime>2026-12-28 10:30</sourcetime>"
            "<srcMsgCreateTime>1798425000</srcMsgCreateTime><duration>19</duration>"
            "</dataitem>"
            "</datalist></recordinfo>"
        )
        hist_xml = (
            f"<msg><appmsg><title>复盘聊天记录</title><type>19</type>"
            f"<recorditem>{inner_rec}</recorditem></appmsg></msg>"
        )

        t_alice = _e2e_msg_table("wxid_alice")
        mconn = sqlite3.connect(msg_db)
        mconn.execute(
            f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, 0, ?, NULL, NULL)',
            (88, "98088", (19 << 32) | 49, 1798425100, hist_xml),
        )
        mconn.commit()
        mconn.close()

        await watcher.poll_once()
        for _ in range(30):
            if bot.sent_files:
                break
            await asyncio.sleep(0.04)

        assert len(bot.sent_files) == 1
        sent_card = bot.sent_files[0]
        btn = sent_card["buttons"][0][0]
        btn_url = getattr(btn, "url", None) or getattr(getattr(btn, "type", None), "url", "")
        assert "https://reader.e2e.example.com/history/" in btn_url and "?sig=" in btn_url

        parsed_u = urlsplit(btn_url)
        hid = parsed_u.path.rsplit("/", 1)[-1]
        sig = parsed_u.query.split("sig=", 1)[1]

        async with httpx.AsyncClient() as http_cli:
            shell_r = await http_cli.get(f"{reader_base}/history/{hid}?sig={sig}")
            assert shell_r.status_code == 200 and "topTitle" in shell_r.text

            data_r = await http_cli.post(f"{reader_base}/history/{hid}/data", json={"sig": sig})
            assert data_r.status_code == 200
            payload = data_r.json()
            assert payload["title"] == "复盘聊天记录"
            assert payload["dateText"] == "2026年12月27日 至 2026年12月28日"
            assert len(payload["items"]) == 2
            assert payload["items"][0]["sender"] == "AliceChen (阿丽)"
            assert payload["items"][0]["senderId"] == "wxid_alice"

            av_r = await http_cli.get(f"{reader_base}{payload['items'][0]['avatarUrl']}")
            assert av_r.status_code == 200 and av_r.content == alice_avatar_png

            img_r = await http_cli.get(f"{reader_base}{payload['items'][0]['mediaUrl']}")
            assert img_r.status_code == 200 and img_r.content == raw_pic

            vid_r = await http_cli.get(
                f"{reader_base}{payload['items'][1]['mediaUrl']}",
                headers={"Range": "bytes=8-23"},
            )
            assert vid_r.status_code == 206
            assert vid_r.content == raw_mp4[8:24]
    finally:
        await core.stop()
        sse_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sse_task
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()
        pool.close()





