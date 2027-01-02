"""P1 Runtime, container security, PulseAudio isolation, CPU & input hygiene tests (Spec 1.3, 2.3, 2.4, 3)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_tg_bridge_privilege_drop_and_socket_group_sharing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wechat_box.server import WeChatdServer

    df_bridge = (REPO_ROOT / "Dockerfile.bridge").read_text(encoding="utf-8")
    assert "groupadd -g 10001 wxbridge" in df_bridge
    assert "useradd -u 10001 -g 10001" in df_bridge
    assert 'ENTRYPOINT ["/usr/local/bin/bridge-entrypoint.sh"]' in df_bridge

    bridge_ep_path = REPO_ROOT / "docker" / "bridge-entrypoint.sh"
    assert bridge_ep_path.is_file()
    raw_ep = bridge_ep_path.read_bytes()
    assert b"\r" not in raw_ep, "bridge-entrypoint.sh must use LF line endings"
    ep_text = raw_ep.decode("utf-8")
    assert "setpriv --reuid=10001 --regid=10001 --clear-groups" in ep_text
    assert "chown -R 10001:10001 /app/data" in ep_text

    compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "chown root:10001 /run/wxbridge /run/wxbridge/staging" in compose_text
    assert "chmod 2770 /run/wxbridge /run/wxbridge/staging" in compose_text
    assert "chmod 640 /run/wxbridge/token" in compose_text
    # Per C3 user decision, keep NET_ADMIN & /dev/net/tun in compose.yaml for WECHAT_PROXY compatibility
    assert "NET_ADMIN" in compose_text
    assert "/dev/net/tun:/dev/net/tun" in compose_text

    # Verify WeChatdServer inherits non-zero parent directory st_gid on Unix socket
    chown_calls: list[tuple[Any, int, int]] = []

    class _DummyQueue:
        queue_depth = 0

        def is_wedged(self) -> bool:
            return False

    sock_dir = tmp_path / "wxbridge"
    sock_dir.mkdir()
    sock_path = sock_dir / "wechatd.sock"

    srv = WeChatdServer(
        token="secret",
        watcher=None,
        ui_queue=_DummyQueue(),  # type: ignore[arg-type]
        atspi=None,  # type: ignore[arg-type]
        supervisor=None,
        sock_path=sock_path,
        staging_dir=tmp_path / "staging",
        token_file=tmp_path / "token",
    )

    class _FakeUnixSite:
        def __init__(self, runner: Any, path: str) -> None:
            self.path = Path(path)

        async def start(self) -> None:
            self.path.write_bytes(b"")

    orig_stat = Path.stat

    def _fake_stat(self_p: Path, *a: Any, **kw: Any) -> Any:
        st = orig_stat(self_p, *a, **kw)
        if self_p == sock_dir:
            return SimpleNamespace(st_gid=10001, st_mode=st.st_mode)
        return st

    monkeypatch.setattr("aiohttp.web.UnixSite", _FakeUnixSite)
    monkeypatch.setattr(Path, "stat", _fake_stat)
    monkeypatch.setattr("os.chown", lambda p, u, g: chown_calls.append((Path(p), u, g)), raising=False)

    await srv.start()
    try:
        assert chown_calls == [(sock_path, -1, 10001)]
    finally:
        await srv.stop()


def test_persistent_machine_id_generation_and_entrypoint_env_hygiene(tmp_path: Path) -> None:
    from wechat_box.process import ensure_persistent_machine_id, sanitize_wechat_env

    home1 = tmp_path / "home1"
    etc1 = tmp_path / "etc" / "machine-id"
    dbus1 = tmp_path / "dbus" / "machine-id"
    etc1.parent.mkdir(parents=True)
    dbus1.parent.mkdir(parents=True)
    # Simulate baked-in static GHCR layer machine-id
    dbus1.write_text("f86540c3251d288b345a30e16b37d84c\n", encoding="utf-8")

    mid1 = ensure_persistent_machine_id(home1, etc_machine_id=etc1, dbus_machine_id=dbus1)
    assert len(mid1) == 32 and all(c in "0123456789abcdef" for c in mid1)
    assert mid1 != "f86540c3251d288b345a30e16b37d84c"
    assert etc1.read_text(encoding="utf-8").strip() == mid1
    assert dbus1.read_text(encoding="utf-8").strip() == mid1
    assert (home1 / ".wxbridge" / "machine-id").read_text(encoding="utf-8").strip() == mid1

    # Second boot reuses the exact same persisted machine-id even if container layer resets /var/lib/dbus/machine-id
    dbus1.write_text("f86540c3251d288b345a30e16b37d84c\n", encoding="utf-8")
    mid1_again = ensure_persistent_machine_id(home1, etc_machine_id=etc1, dbus_machine_id=dbus1)
    assert mid1_again == mid1
    assert dbus1.read_text(encoding="utf-8").strip() == mid1

    # Distinct instance gets a distinct random machine-id
    home2 = tmp_path / "home2"
    mid2 = ensure_persistent_machine_id(
        home2,
        etc_machine_id=tmp_path / "etc2" / "machine-id",
        dbus_machine_id=tmp_path / "dbus2" / "machine-id",
    )
    assert len(mid2) == 32 and mid2 != mid1

    # Verify wechat-entrypoint.sh LF endings, machine-id persistence, and removal of ELECTRON_DISABLE_SANDBOX
    wx_ep_raw = (REPO_ROOT / "docker" / "wechat-entrypoint.sh").read_bytes()
    assert b"\r" not in wx_ep_raw
    wx_ep = wx_ep_raw.decode("utf-8")
    assert "machine-id" in wx_ep
    assert "ELECTRON_DISABLE_SANDBOX" not in wx_ep
    cleaned_env = sanitize_wechat_env({})
    assert "ELECTRON_DISABLE_SANDBOX" not in cleaned_env


@pytest.mark.asyncio
async def test_pulseaudio_home_isolation_and_neutral_device_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wechat_box.process import ProcessSupervisor, SupervisorConfig, build_pulseaudio_setup_commands

    cmds = build_pulseaudio_setup_commands()
    flat = " ".join(" ".join(c) for c in cmds)
    assert "WeChatVirtual" not in flat
    assert "Built-in_Audio" in flat

    spawned_envs: dict[str, dict[str, str]] = {}

    async def _fake_spawn_support(self_sup: Any, name: str, cmd: list[str], env: dict[str, str] | None = None) -> None:
        spawned_envs[name] = dict(env or {})
        self_sup._support_procs[name] = SimpleNamespace(pid=4321, returncode=None)

    async def _fake_subproc_exec(*cmd: str, **kw: Any) -> Any:
        return SimpleNamespace(
            returncode=0,
            wait=lambda: asyncio.sleep(0, result=0),
            communicate=lambda: asyncio.sleep(0, result=(b"", b"")),
        )

    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")
    monkeypatch.setattr(ProcessSupervisor, "_spawn_support", _fake_spawn_support)
    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_subproc_exec)

    host_mounted_home = tmp_path / "wechat_home_uid_1001"
    host_mounted_home.mkdir()
    sup = ProcessSupervisor(SupervisorConfig(wechat_home=host_mounted_home))
    await sup._start_pulseaudio_virtual_mic({"HOME": host_mounted_home.as_posix(), "DISPLAY": ":1"})

    assert sup.virtual_mic_ready is True
    pa_env = spawned_envs["pulseaudio"]
    assert pa_env["HOME"] != host_mounted_home.as_posix()
    assert not Path(pa_env["HOME"]).is_relative_to(host_mounted_home)
    assert "PULSE_STATE_PATH" in pa_env and not Path(pa_env["PULSE_STATE_PATH"]).is_relative_to(host_mounted_home)
    assert "PULSE_RUNTIME_PATH" in pa_env
    assert "PULSE_COOKIE" in pa_env
    assert sup.pulse_client_env.get("PULSE_COOKIE") == pa_env["PULSE_COOKIE"]


def test_tun2socks_default_cgnat_ipv4_and_ipv6_leak_guard(tmp_path: Path) -> None:
    from wechat_box.config import load_daemon_config
    from wechat_box.process import (
        DEFAULT_TUN_IPV4,
        Tun2SocksManager,
        build_tun_ipv6_guard_commands,
        build_tun_route_commands,
        generate_tun2socks_config,
        parse_proxy_url,
    )

    assert DEFAULT_TUN_IPV4 == "100.115.92.1"
    proxy = parse_proxy_url("socks5://203.0.113.10:1080")
    yaml_text = generate_tun2socks_config(proxy)
    assert "ipv4: 100.115.92.1" in yaml_text
    assert "198.18.0.1" not in yaml_text

    route_cmds = build_tun_route_commands("203.0.113.10", "172.18.0.1", "eth0")
    assert ["ip", "addr", "replace", "100.115.92.1/30", "dev", "tun0"] in route_cmds

    mgr = Tun2SocksManager("socks5://203.0.113.10:1080", config_path=tmp_path / "t.yaml")
    assert mgr.tun_ipv4 == "100.115.92.1"

    cfg = load_daemon_config(env={"WECHAT_TUN_IPV4": "100.120.1.1"})
    assert cfg.tun_ipv4 == "100.120.1.1"

    sysctl_cmds, fallback_v6_route, teardown_v6_route = build_tun_ipv6_guard_commands()
    assert any("disable_ipv6=1" in " ".join(c) for c in sysctl_cmds)
    assert fallback_v6_route[:4] == ["ip", "-6", "route", "replace"]
    assert "unreachable" in fallback_v6_route
    assert teardown_v6_route[:4] == ["ip", "-6", "route", "del"]


@pytest.mark.asyncio
async def test_voip_manager_skips_atspi_when_logged_out_or_single_main_window() -> None:
    from wechat_box.atspi_tree import AtspiNode
    from wechat_box.voip import VoipManager

    atspi_calls = 0
    ring_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="语音通话",
                bounds=(900, 10, 340, 110),
                children=[
                    AtspiNode(role="label", name="张三", bounds=(960, 20, 100, 24)),
                    AtspiNode(role="label", name="邀请你语音通话", bounds=(960, 50, 150, 24)),
                    AtspiNode(role="push button", name="拒绝", bounds=(1120, 36, 40, 40)),
                    AtspiNode(role="push button", name="接受", bounds=(1180, 36, 40, 40)),
                ],
            )
        ],
    )

    class _CountingAtspi:
        def get_wechat_root(self) -> AtspiNode | None:
            nonlocal atspi_calls
            atspi_calls += 1
            return ring_tree

        def get_voip_window_root(self, **_kw: Any) -> AtspiNode | None:
            nonlocal atspi_calls
            atspi_calls += 1
            return ring_tree

    events: list[tuple[str, dict[str, Any]]] = []
    watcher = SimpleNamespace(
        get_contacts=lambda: [{"wxid": "wxid_zs", "nickname": "张三"}],
        emit_event=lambda t, p: events.append((t, p)),
    )

    vis_windows: tuple[set[int], list[str]] = ({100}, ["微信"])
    voip = VoipManager(
        atspi=_CountingAtspi(),  # type: ignore[arg-type]
        watcher=watcher,
        poll_interval=0.4,
        online=False,
        visible_windows_fn=lambda: vis_windows,
    )

    # 1. Pre-login (`online=False`): zero AT-SPI2 calls!
    await voip.poll_once()
    assert atspi_calls == 0
    assert voip._next_poll_interval() >= 1.5

    # 2. Online, but X11 shows only single main window `"微信"`: zero AT-SPI2 calls & relaxed 1.0s interval!
    voip.set_online(True)
    await voip.poll_once()
    assert atspi_calls == 0
    assert voip._next_poll_interval() >= 1.0

    # 3. Secondary call banner window appears on X11: immediately inspects AT-SPI2 and emits `call.offered`
    vis_windows = ({100}, ["微信", ""])
    await voip.poll_once()
    assert atspi_calls == 1
    assert len(events) == 1 and events[0][0] == "call.offered"
    assert voip._next_poll_interval() == pytest.approx(0.4)

    # 4. Logging out finishes active call immediately
    voip.set_online(False)
    await voip.poll_once()
    assert events[-1][0] == "call.ended"


def test_xtest_driver_humanized_step_motion_and_randomized_hold_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wechat_box.x11_input import _XTestDriver

    motions: list[tuple[int, int]] = []
    buttons: list[tuple[int, int]] = []
    keys: list[tuple[int, int]] = []
    sleeps: list[float] = []

    class _FakeLibX11:
        def XOpenDisplay(self, _name: bytes) -> int:
            return 1

        def XDefaultScreen(self, _dpy: int) -> int:
            return 0

        def XDefaultRootWindow(self, _dpy: int) -> int:
            return 10

        def XGetWindowAttributes(self, _dpy: int, _root: int, attrs_ptr: Any) -> int:
            attrs_ptr._obj.width = 1280
            attrs_ptr._obj.height = 800
            return 1

        def XStringToKeysym(self, name: bytes) -> int:
            return sum(name) + 100

        def XKeysymToKeycode(self, _dpy: int, sym: int) -> int:
            return (sym % 200) + 10

        def XFlush(self, _dpy: int) -> int:
            return 1

        def XSync(self, _dpy: int, _discard: int) -> int:
            return 1

        def XCloseDisplay(self, _dpy: int) -> int:
            return 0

    class _FakeLibXtst:
        def XTestFakeMotionEvent(self, _dpy: int, _scr: int, x: int, y: int, _delay: int) -> int:
            motions.append((x, y))
            return 1

        def XTestFakeButtonEvent(self, _dpy: int, btn: int, is_press: int, _delay: int) -> int:
            buttons.append((btn, is_press))
            return 1

        def XTestFakeKeyEvent(self, _dpy: int, kc: int, is_press: int, _delay: int) -> int:
            keys.append((kc, is_press))
            return 1

    monkeypatch.setattr("wechat_box.x11_input._get_libx11", lambda: _FakeLibX11())
    monkeypatch.setattr("wechat_box.x11_input._get_libxtst", lambda: _FakeLibXtst())
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(float(s)))

    # 1. Humanized driver (`humanize=True`): interpolated approach steps + non-constant >=20ms hold
    drv_human = _XTestDriver(":1", humanize=True)
    assert drv_human.click(500, 300) is True
    assert len(motions) >= 3
    final_x, final_y = motions[-1]
    assert abs(final_x - 500) <= 1 and abs(final_y - 300) <= 1
    assert buttons == [(1, 1), (1, 0)]
    assert any(0.020 <= s <= 0.065 for s in sleeps), f"Expected humanized hold sleep in {sleeps}"

    sleeps.clear()
    assert drv_human.hotkey(["ctrl", "v"]) is True
    assert len(keys) == 4
    assert any(0.020 <= s <= 0.065 for s in sleeps), f"Expected key hold sleep in {sleeps}"

    # 2. Deterministic fast driver (`humanize=False`): exact single-step coords for unit tests
    motions.clear()
    sleeps.clear()
    drv_fast = _XTestDriver(":1", humanize=False)
    assert drv_fast.click(500, 300) is True
    assert motions == [(500, 300)]
