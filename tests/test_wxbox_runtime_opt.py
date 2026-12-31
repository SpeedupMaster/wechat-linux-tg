"""Behavior-driven tests for wechat_box runtime stability, performance, and config parity optimizations."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from wechat_box.__main__ import (
    DaemonConfig,
    WeChatBoxDaemon,
    discover_db_storage_dir,
    load_daemon_config,
)
from wechat_box.atspi_tree import (
    AtspiNode,
    LinuxAtspiBackend,
    async_click_node,
    async_get_wechat_root,
)
from wechat_box.process import ProcessSupervisor, SupervisorConfig, Tun2SocksManager
from wechat_box.server import WeChatdServer
from wechat_box.ui_queue import UIQueue, UIQueueError
from wechat_box.voip import VoipManager
from wechat_box.x11_input import JitterConfig, LinuxX11Backend, PulseAudioPlayer

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. tun2socks >64KB stderr drain (prevents pipe buffer deadlock)
# ---------------------------------------------------------------------------


async def test_tun2socks_stderr_drain_does_not_deadlock_over_64kb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Spawning a noisy tun2socks child (>128 KiB stderr) must never block or deadlock."""
    script = tmp_path / "noisy_tun.py"
    script.write_text(
        "import sys\n"
        "for i in range(1600):\n"
        "    sys.stderr.write(f'warn line {i:04d} ' + ('X' * 90) + '\\n')\n"
        "sys.stderr.flush()\n",
        encoding="utf-8",
    )

    mgr = Tun2SocksManager(
        "socks5://127.0.0.1:1080",
        config_path=tmp_path / "tun.yaml",
        binary=sys.executable,
    )

    async def _fake_detect_default_route() -> tuple[str, str]:
        return ("172.18.0.1", "eth0")

    orig_create_subproc = asyncio.create_subprocess_exec

    async def _intercept_subproc(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        if args and str(args[0]) == "ip":
            return await orig_create_subproc(
                sys.executable,
                "-c",
                "import sys; sys.exit(0)",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        # Replace binary invocation with our noisy stderr script
        return await orig_create_subproc(
            sys.executable,
            str(script),
            stdout=kwargs.get("stdout"),
            stderr=kwargs.get("stderr"),
        )

    monkeypatch.setattr(mgr, "_detect_default_route", _fake_detect_default_route)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _intercept_subproc)

    with caplog.at_level(logging.WARNING, logger="wechat_box.process"):
        await mgr.start()
        assert mgr._proc is not None
        assert mgr._stderr_task is not None
        # Without stderr draining, >128 KiB fills the OS 64 KiB pipe and deadlocks forever!
        rc = await asyncio.wait_for(mgr._proc.wait(), timeout=5.0)
        assert rc == 0
        await asyncio.wait_for(mgr._stderr_task, timeout=5.0)
        await mgr.stop()

    assert mgr._stderr_task is None
    assert any("tun2socks: warn line 0000" in rec.message for rec in caplog.records)
    assert any("tun2socks: warn line 1599" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 2. ProcessSupervisor: restart_wechat vs watchdog no double-spawn & health
# ---------------------------------------------------------------------------


class _FakeProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self._done = asyncio.Event()
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True
        self.finish(0)

    def kill(self) -> None:
        self.killed = True
        self.finish(-9)

    def finish(self, code: int = 0) -> None:
        if self.returncode is None:
            self.returncode = code
            self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        assert self.returncode is not None
        return self.returncode


async def test_supervisor_restart_wechat_vs_watchdog_no_double_spawn() -> None:
    """Explicit restart_wechat() must NEVER cause _wechat_watchdog() to spawn a duplicate WeChat."""
    sup = ProcessSupervisor(SupervisorConfig(restart_backoff_sec=0.05))
    spawned: list[_FakeProc] = []

    async def _fake_spawn_wechat() -> int:
        proc = _FakeProc(pid=1000 + len(spawned))
        spawned.append(proc)
        sup._wechat_proc = proc  # type: ignore[assignment]
        return proc.pid

    sup._spawn_wechat = _fake_spawn_wechat  # type: ignore[method-assign]
    await sup._spawn_wechat()
    sup._watchdog_task = asyncio.create_task(sup._wechat_watchdog())
    try:
        await asyncio.sleep(0.03)
        new_pid = await sup.restart_wechat()
        assert new_pid == 1001
        assert len(spawned) == 2

        # Wait well past restart_backoff_sec; watchdog must NOT spawn a 3rd process!
        await asyncio.sleep(0.25)
        assert len(spawned) == 2
        assert sup.wechat_pid == 1001

        # Now simulate an unexpected crash -> watchdog SHOULD respawn exactly once.
        spawned[-1].finish(137)
        for _ in range(30):
            if len(spawned) == 3:
                break
            await asyncio.sleep(0.02)
        assert len(spawned) == 3
        assert sup.wechat_pid == 1002
    finally:
        await sup.stop()


async def test_supervisor_support_daemon_supervision_and_health() -> None:
    """ProcessSupervisor.is_healthy reports dead daemons and watchdog auto-restarts them."""
    sup = ProcessSupervisor(SupervisorConfig(restart_backoff_sec=0.02))
    xvnc_proc = _FakeProc(pid=2001)
    openbox_proc = _FakeProc(pid=2002)
    sup._support_procs["xvnc"] = xvnc_proc  # type: ignore[assignment]
    sup._support_procs["openbox"] = openbox_proc  # type: ignore[assignment]
    sup._support_specs["openbox"] = (["openbox"], {"DISPLAY": ":1"})
    sup._support_backoff["openbox"] = 0.02
    sup._support_next_retry["openbox"] = 0.0

    ok, reasons = sup.is_healthy()
    assert ok is True
    assert reasons == []

    # Simulate openbox crash
    openbox_proc.finish(1)
    ok, reasons = sup.is_healthy()
    assert ok is False
    assert "openbox_dead" in reasons

    restarted: list[str] = []

    async def _fake_spawn_support(name: str, cmd: list[str], env: dict[str, str] | None = None) -> None:
        restarted.append(name)
        sup._support_procs[name] = _FakeProc(pid=2100)  # type: ignore[assignment]

    sup._spawn_support = _fake_spawn_support  # type: ignore[method-assign]
    await sup._supervise_support_daemons_once()
    assert restarted == ["openbox"]
    ok_after, reasons_after = sup.is_healthy()
    assert ok_after is True
    assert reasons_after == []


# ---------------------------------------------------------------------------
# 3. x11_input subprocess timeout kills hung child & releases UIQueue._lock
# ---------------------------------------------------------------------------


async def test_x11_input_subprocess_timeout_kills_child_and_releases_ui_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hung X11 / paplay subprocesses are killed on timeout and never deadlock UIQueue._lock."""
    x11 = LinuxX11Backend(display=":99", jitter=JitterConfig(enabled=False), cmd_timeout=0.15)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="timed out"):
        await x11._run_cmd([sys.executable, "-c", "import time; time.sleep(30)"])
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0

    # Also verify PulseAudioPlayer.play_wav kills hung paplay subprocess on timeout
    wav_path = tmp_path / "sample.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)

    monkeypatch.setattr("wechat_box.x11_input.shutil.which", lambda _name: sys.executable)
    orig_exec = asyncio.create_subprocess_exec

    async def _hung_paplay(*_args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        return await orig_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            stdin=kwargs.get("stdin"),
            stdout=kwargs.get("stdout"),
            stderr=kwargs.get("stderr"),
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _hung_paplay)
    player = PulseAudioPlayer(cmd_timeout=0.15)
    t1 = time.monotonic()
    with pytest.raises(TimeoutError, match="paplay timed out"):
        await player.play_wav(wav_path)
    assert (time.monotonic() - t1) < 2.0

    # Verify UIQueue._lock is cleanly released when an X11 command times out inside UIQueue
    class _HangingOnceX11:
        def __init__(self) -> None:
            self.calls = 0

        async def capture_screen_png(self) -> bytes:
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("X11 command timed out")
            return b"\x89PNG\r\n\x1a\n"

    class _DummyAtspi:
        def get_wechat_root(self) -> AtspiNode | None:
            return None

        def click_node(self, node: AtspiNode) -> bool:
            return False

    ui = UIQueue(
        atspi=_DummyAtspi(),  # type: ignore[arg-type]
        x11=_HangingOnceX11(),  # type: ignore[arg-type]
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
    )
    with pytest.raises(TimeoutError):
        await ui.capture_screen()
    assert ui.queue_depth == 0
    assert ui.is_wedged(0.0) is False
    # Lock must be free for the next operation
    assert await ui.capture_screen() == b"\x89PNG\r\n\x1a\n"


# ---------------------------------------------------------------------------
# 4. AT-SPI2 15,000 budget, defunct pruning, truncation warning & single-thread executor
# ---------------------------------------------------------------------------


async def test_atspi_budget_defunct_pruning_truncation_warning_and_single_thread(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """LinuxAtspiBackend enforces 15000/32 defaults, prunes defunct subtrees, warns on truncation, and pins 1 thread."""
    default_backend = LinuxAtspiBackend()
    assert default_backend._max_nodes == 15000
    assert default_backend._max_depth == 32

    seen_threads: list[tuple[int, str]] = []

    class _FakeStateSet:
        def __init__(self, states: list[str]) -> None:
            self._states = states

        def get_states(self) -> list[str]:
            return list(self._states)

    class _FakeAction:
        def get_n_actions(self) -> int:
            return 1

        def get_action_name(self, _idx: int) -> str:
            return "click"

        def do_action(self, _idx: int) -> bool:
            seen_threads.append((threading.get_ident(), threading.current_thread().name))
            return True

    class _FakeAcc:
        def __init__(
            self,
            role: str,
            name: str,
            *,
            states: list[str] | None = None,
            children: list[_FakeAcc] | None = None,
            forbid_children: bool = False,
        ) -> None:
            self._role = role
            self._name = name
            self._states = states or ["visible", "showing"]
            self._children = list(children or [])
            self._forbid = forbid_children

        def get_role_name(self) -> str:
            return self._role

        def get_name(self) -> str:
            return self._name

        def get_text_iface(self) -> None:
            return None

        def get_state_set(self) -> _FakeStateSet:
            return _FakeStateSet(self._states)

        def get_component_iface(self) -> None:
            return None

        def get_action_iface(self) -> _FakeAction:
            return _FakeAction()

        def get_child_count(self) -> int:
            if self._forbid:
                raise AssertionError(f"Defunct subtree {self._name!r} must be pruned before reading children")
            return len(self._children)

        def get_child_at_index(self, idx: int) -> _FakeAcc:
            return self._children[idx]

    class _FakeAtspiMod:
        CoordType = SimpleNamespace(SCREEN=0)

        def __init__(self, app: _FakeAcc) -> None:
            self._desktop = _FakeAcc("desktop", "desktop", children=[app])

        def get_desktop(self, _idx: int) -> _FakeAcc:
            seen_threads.append((threading.get_ident(), threading.current_thread().name))
            return self._desktop

        @staticmethod
        def state_get_name(st: str) -> str:
            return st

    defunct_branch = _FakeAcc(
        "panel",
        "stale_defunct",
        states=["defunct"],
        children=[_FakeAcc("label", "never_visited")],
        forbid_children=True,
    )
    live_children = [_FakeAcc("label", f"item_{i}") for i in range(8)]
    app = _FakeAcc("application", "wechat", children=[defunct_branch, *live_children])

    backend = LinuxAtspiBackend(max_nodes=5, max_depth=32)
    backend._atspi = _FakeAtspiMod(app)
    try:
        with caplog.at_level(logging.WARNING, logger="wechat_box.ui.atspi_driver"):
            root1 = await async_get_wechat_root(backend)
            root2 = await async_get_wechat_root(backend)
            assert root1 is not None
            assert root2 is not None
            clicked = await async_click_node(backend, root1)
            assert clicked is True

        # Defunct node was present as leaf with zero children traversed
        assert root1.children[0].name == "stale_defunct"
        assert root1.children[0].children == []
        # Truncation warning emitted once (throttled across back-to-back calls)
        trunc_warns = [r for r in caplog.records if "truncated at max_nodes=5" in r.message]
        assert len(trunc_warns) == 1
        # All AT-SPI operations ran on the exact same dedicated wxbox-atspi thread!
        assert len(seen_threads) == 3
        tids = {tid for tid, _ in seen_threads}
        assert len(tids) == 1
        assert all(tname.startswith("wxbox-atspi") for _, tname in seen_threads)
    finally:
        backend.close()


# ---------------------------------------------------------------------------
# 5. UIQueue title verify retries & file-chooser safety in publish_moment
# ---------------------------------------------------------------------------


async def test_ui_queue_title_verify_retries_and_modal_file_chooser_safety(tmp_path: Path) -> None:
    """UIQueue retries transient title mismatches and blocks blind Ctrl+L when main chat holds focus."""

    class _EventualTitleAtspi:
        def __init__(self) -> None:
            self.reads = 0

        def get_wechat_root(self) -> AtspiNode:
            self.reads += 1
            # First two reads show stale chat title; 3rd read reflects switched chat "Alice"
            title = "Alice" if self.reads >= 4 else "OldChat"
            return AtspiNode(
                role="application",
                name="wechat",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(role="entry", name="搜索", bounds=(80, 20, 200, 30)),
                    AtspiNode(role="heading", name="chat_title", text=title, bounds=(340, 20, 200, 32)),
                    AtspiNode(
                        role="text",
                        name="输入",
                        bounds=(340, 650, 800, 100),
                        states=frozenset({"visible", "editable", "focused"}),
                    ),
                    AtspiNode(role="push button", name="发送", bounds=(1180, 750, 70, 32)),
                ],
            )

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _RecorderX11:
        def __init__(self) -> None:
            self.ops: list[tuple[str, Any]] = []

        async def set_clipboard_text(self, text: str) -> None:
            self.ops.append(("clip", text))

        async def set_clipboard_png(self, _b: bytes) -> None:
            pass

        async def set_clipboard_files(self, _p: Any) -> None:
            pass

        async def hotkey(self, *keys: str) -> None:
            self.ops.append(("hotkey", keys))

        async def key_press(self, key: str) -> None:
            self.ops.append(("key", key))

        async def type_text(self, text: str) -> None:
            self.ops.append(("type", text))

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            self.ops.append(("click", (x, y, button)))

        async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
            pass

        async def mouse_up(self, *, button: int = 1) -> None:
            pass

        async def key_down(self, key: str) -> None:
            pass

        async def key_up(self, key: str) -> None:
            pass

        async def capture_screen_png(self) -> bytes:
            return b""

    class _WatcherStub:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {"expected_titles": ["Alice"], "search_term": "Alice", "is_group": False}

        def get_max_local_id(self, _tid: str) -> int:
            return 10

        async def wait_for_outbound_message(self, _tid: str, after_id: int, timeout: float = 5.0) -> dict[str, Any]:
            return {"local_id": after_id + 1, "svr_id": "778899", "msg_uid": f"wxid_alice:{after_id + 1}"}

    x11 = _RecorderX11()
    ui = UIQueue(
        atspi=_EventualTitleAtspi(),  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=_WatcherStub(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        title_verify_retries=3,
        title_verify_interval_ms=5.0,
    )
    res = await ui.send_text("wxid_alice", "hello after retry")
    assert res["ok"] is True
    assert res["local_id"] == 11

    # Now test _supply_files_to_dialog safety guard when main chat holds focus with NO file chooser!
    img = tmp_path / "photo.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")

    x11_main = _RecorderX11()
    main_chat_only = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="heading", name="chat_title", text="Alice", bounds=(340, 20, 200, 32)),
            AtspiNode(
                role="text",
                name="输入",
                bounds=(340, 650, 800, 100),
                states=frozenset({"visible", "editable", "focused"}),
            ),
        ],
    )
    ui_guard = UIQueue(
        atspi=SimpleNamespace(get_wechat_root=lambda: main_chat_only, click_node=lambda _n: False),  # type: ignore[arg-type]
        x11=x11_main,  # type: ignore[arg-type]
        watcher=_WatcherStub(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    with pytest.raises(UIQueueError) as exc_info:
        await ui_guard._supply_files_to_dialog([img])
    assert exc_info.value.code == "moments_ui_unavailable"
    assert x11_main.ops == []  # ZERO blind Ctrl+L, clipboard path, or Return injected!

    # When a file chooser dialog IS present, _supply_files_to_dialog proceeds normally.
    x11_dlg = _RecorderX11()
    with_chooser = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="file chooser", name="打开", bounds=(200, 100, 700, 500)),
        ],
    )
    ui_ok = UIQueue(
        atspi=SimpleNamespace(get_wechat_root=lambda: with_chooser, click_node=lambda _n: False),  # type: ignore[arg-type]
        x11=x11_dlg,  # type: ignore[arg-type]
        watcher=_WatcherStub(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    await ui_ok._supply_files_to_dialog([img])
    assert ("hotkey", ("ctrl", "l")) in x11_dlg.ops
    assert ("key", "Return") in x11_dlg.ops


# ---------------------------------------------------------------------------
# 6. discover_db_storage_dir multi-account newest-mtime selection
# ---------------------------------------------------------------------------


def test_discover_db_storage_dir_picks_newest_mtime_multi_account(tmp_path: Path) -> None:
    """Multi-account discovery must pick the account with the newest .db/.db-wal mtime, not alphabetical."""
    base = tmp_path / "xwechat_files"
    d_aaa = base / "wxid_aaa" / "db_storage" / "message"
    d_mmm = base / "wxid_mmm" / "db_storage" / "message"
    d_zzz = base / "wxid_zzz" / "db_storage" / "message"
    d_empty = base / "wxid_000_empty" / "db_storage"
    for d in (d_aaa, d_mmm, d_zzz, d_empty):
        d.mkdir(parents=True)

    f_aaa = d_aaa / "message_0.db"
    f_mmm_db = d_mmm / "message_0.db"
    f_mmm_wal = d_mmm / "message_0.db-wal"
    f_zzz = d_zzz / "message_0.db"
    for f in (f_aaa, f_mmm_db, f_mmm_wal, f_zzz):
        f.write_bytes(b"SQLite format 3\x00")

    base_ns = 1_760_000_000_000_000_000
    os.utime(f_aaa, ns=(base_ns, base_ns + 1_000_000))
    os.utime(f_zzz, ns=(base_ns, base_ns + 2_000_000))
    os.utime(f_mmm_db, ns=(base_ns, base_ns + 500_000))
    # WAL file on wxid_mmm is the freshest!
    os.utime(f_mmm_wal, ns=(base_ns, base_ns + 9_000_000))

    picked = discover_db_storage_dir(tmp_path)
    assert picked == base / "wxid_mmm" / "db_storage"


# ---------------------------------------------------------------------------
# 7. load_daemon_config full config.example.toml parity & env overrides
# ---------------------------------------------------------------------------


def test_load_daemon_config_full_config_example_toml_parity_and_env_overrides() -> None:
    """All config.example.toml [ui], [watcher], and [media] keys must be parsed & env-overridable."""
    example = REPO_ROOT / "config.example.toml"
    cfg = load_daemon_config(env={}, config_path=example)
    assert cfg.strict_title_verify is True
    assert cfg.title_verify_retries == 3
    assert cfg.title_verify_interval_ms == pytest.approx(200.0)
    assert cfg.send_timeout_s == pytest.approx(30.0)
    assert cfg.start_from_high_watermark is True
    assert cfg.wait_backoff_s == (0.5, 1.0, 2.0, 4.0, 6.0)

    overridden = load_daemon_config(
        env={
            "WXBRIDGE_CONFIG": str(example),
            "UI_STRICT_TITLE_VERIFY": "false",
            "UI_TITLE_VERIFY_RETRIES": "5",
            "UI_TITLE_VERIFY_INTERVAL_MS": "150",
            "UI_SEND_TIMEOUT_S": "45",
            "WATCHER_START_FROM_HIGH_WATERMARK": "0",
            "MEDIA_WAIT_BACKOFF_S": "0.2, 0.5, 1.5",
        }
    )
    assert overridden.strict_title_verify is False
    assert overridden.title_verify_retries == 5
    assert overridden.title_verify_interval_ms == pytest.approx(150.0)
    assert overridden.send_timeout_s == pytest.approx(45.0)
    assert overridden.start_from_high_watermark is False
    assert overridden.wait_backoff_s == (0.2, 0.5, 1.5)


def test_daemon_switch_active_db_dir_prefers_setter_methods(tmp_path: Path) -> None:
    """WeChatBoxDaemon._switch_active_db_dir uses set_storage_dir & set_media_root(reset_account=True) when available."""
    cfg = DaemonConfig(
        wechat_home=tmp_path,
        sock_path=None,
        tcp_host="127.0.0.1",
        tcp_port=0,
        token="tok",
        staging_dir=tmp_path / "staging",
    )
    daemon = WeChatBoxDaemon(cfg)
    try:
        calls: list[tuple[str, Any]] = []
        daemon._pool = SimpleNamespace(set_storage_dir=lambda d: calls.append(("pool", d)))
        daemon._watcher = SimpleNamespace(
            set_media_root=lambda d, reset_account=False: calls.append(("watcher", (d, reset_account)))
        )
        new_db = tmp_path / "xwechat_files" / "wxid_new" / "db_storage"
        daemon._switch_active_db_dir(new_db)
        assert calls == [
            ("pool", new_db),
            ("watcher", (new_db.parent, True)),
        ]
    finally:
        daemon.atspi.close()


# ---------------------------------------------------------------------------
# 8. Server /v1/status unhealthy 503, orphan staging/SHM sweeps & path-traversal guard
# ---------------------------------------------------------------------------


async def test_server_status_unhealthy_503_orphan_sweeps_and_path_traversal_guard(tmp_path: Path) -> None:
    """Verify /v1/status returns 503 when unhealthy, start() sweeps orphans, and file_path rejects traversal."""
    staging = tmp_path / "staging"
    for orphan in ("wxup_stale", "wxbatch_stale", "wxvoice_stale", "wxpyqup_stale"):
        p = staging / orphan
        p.mkdir(parents=True)
        (p / "junk.bin").write_bytes(b"junk")

    shm_dir = tmp_path / "shm"
    shm_dir.mkdir()
    orphan_shm = shm_dir / "voip_deadcall_1234.shm"
    orphan_shm.write_bytes(b"orphan")

    token_file = tmp_path / "token"
    token_file.write_text("secret-tok", encoding="utf-8")

    health_state = {"sup_ok": True, "sup_reasons": [], "wedged": False}

    fake_sup = SimpleNamespace(
        wechat_pid=1234,
        is_wechat_running=True,
        virtual_mic_ready=True,
        virtual_spk_ready=True,
        virtual_cam_ready=False,
        vnc_listen="127.0.0.1:6080",
        proxy_mode="direct",
        uptime_sec=10.0,
        is_healthy=lambda: (health_state["sup_ok"], list(health_state["sup_reasons"])),
    )
    fake_atspi = SimpleNamespace(
        get_wechat_root=lambda: AtspiNode(
            role="application",
            name="wechat",
            children=[
                AtspiNode(role="push button", name="聊天"),
                AtspiNode(role="push button", name="通讯录"),
            ],
        ),
        click_node=lambda _n: False,
    )
    fake_watcher = SimpleNamespace(
        self_wxid="wxid_me",
        self_nickname="Me",
        is_ready=True,
    )

    class _FakeUI:
        queue_depth = 0

        def is_wedged(self) -> bool:
            return bool(health_state["wedged"])

        async def send_media(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True}

    voip = VoipManager(
        atspi=fake_atspi,  # type: ignore[arg-type]
        ui_queue=_FakeUI(),  # type: ignore[arg-type]
        watcher=fake_watcher,
        supervisor=fake_sup,
        shm_dir=shm_dir,
    )
    server = WeChatdServer(
        token="secret-tok",
        watcher=fake_watcher,
        ui_queue=_FakeUI(),  # type: ignore[arg-type]
        atspi=fake_atspi,  # type: ignore[arg-type]
        supervisor=fake_sup,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=staging,
        token_file=token_file,
    )

    await voip.start()
    await server.start()
    try:
        # Orphan staging dirs & orphan SHM files were swept on startup
        assert list(staging.iterdir()) == []
        assert not orphan_shm.exists()

        base_url = f"http://127.0.0.1:{server.bound_port}"
        headers = {"Authorization": "Bearer secret-tok"}
        async with aiohttp.ClientSession(headers=headers) as http:
            # Healthy -> HTTP 200
            async with http.get(f"{base_url}/v1/status") as r:
                assert r.status == 200
                body = await r.json()
                assert body["healthy"] is True
                assert body["ui_wedged"] is False

            # Supervisor dead daemon -> HTTP 503
            health_state["sup_ok"] = False
            health_state["sup_reasons"] = ["xvnc_dead"]
            async with http.get(f"{base_url}/v1/status") as r:
                assert r.status == 503
                body = await r.json()
                assert body["healthy"] is False
                assert "xvnc_dead" in body["health_issues"]

            # UIQueue wedged -> HTTP 503
            health_state["sup_ok"] = True
            health_state["sup_reasons"] = []
            health_state["wedged"] = True
            async with http.get(f"{base_url}/v1/status") as r:
                assert r.status == 503
                body = await r.json()
                assert body["healthy"] is False
                assert body["ui_wedged"] is True
                assert "ui_queue_wedged" in body["health_issues"]

            # Path traversal & sensitive file_path guards
            for bad_path in (
                "../secret.txt",
                "/etc/passwd",
                "/proc/self/environ",
                str(token_file),
            ):
                async with http.post(
                    f"{base_url}/v1/send/media",
                    json={"thread_id": "wxid_alice", "kind": "file", "file_path": bad_path},
                ) as r:
                    assert r.status == 400, f"Expected 400 for forbidden path {bad_path!r}, got {r.status}"

            # Regular tmp_path file is allowed
            ok_file = tmp_path / "hello.txt"
            ok_file.write_text("hi", encoding="utf-8")
            async with http.post(
                f"{base_url}/v1/send/media",
                json={"thread_id": "wxid_alice", "kind": "file", "file_path": str(ok_file)},
            ) as r:
                assert r.status == 200
    finally:
        await server.stop()
        await voip.stop()


# ---------------------------------------------------------------------------
# 9. Openbox secondary window rules & entrypoint force-copy check
# ---------------------------------------------------------------------------


def test_openbox_secondary_window_rules_and_entrypoint_force_copy() -> None:
    """Openbox rc.xml includes non-maximized centered rules for secondary windows and entrypoint force-copies it."""
    entrypoint = (REPO_ROOT / "docker" / "wechat-entrypoint.sh").read_text(encoding="utf-8")
    assert "cp -f /etc/xdg/openbox/rc.xml" in entrypoint

    rc_root = ET.fromstring((REPO_ROOT / "docker" / "openbox" / "rc.xml").read_text(encoding="utf-8"))
    ns = {"ob": "http://openbox.org/3.4/rc"}
    apps = rc_root.findall(".//ob:application", ns)
    assert apps[0].attrib.get("class") == "wechat*" and apps[0].attrib.get("type") == "normal"

    rules_by_title = {
        app.attrib.get("title"): app
        for app in apps[1:]
        if app.attrib.get("class") == "wechat*" and app.attrib.get("title")
    }
    for title in ("*朋友圈*", "*Moments*", "*图片查看*", "*视频*"):
        assert title in rules_by_title, f"Missing Openbox secondary rule for {title}"
        rule = rules_by_title[title]
        assert rule.findtext("ob:decor", namespaces=ns) == "no"
        assert rule.findtext("ob:maximized", namespaces=ns) == "no"
        assert rule.findtext("ob:position/ob:x", namespaces=ns) == "center"
        assert rule.findtext("ob:position/ob:y", namespaces=ns) == "center"


async def test_support_daemon_crash_loop_applies_exponential_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated support daemon crashes must double restart backoff up to 30s until the daemon stays alive."""
    sup = ProcessSupervisor(SupervisorConfig(restart_backoff_sec=1.0))
    spawned: list[SimpleNamespace] = []
    keep_alive = False

    async def _fake_spawn_exec(*cmd: str, **_kw: Any) -> Any:
        proc = SimpleNamespace(
            pid=5000 + len(spawned),
            returncode=None if keep_alive else 1,
            terminate=lambda: None,
            kill=lambda: None,
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr("shutil.which", lambda _exe: "/usr/bin/openbox")
    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_spawn_exec)

    await sup._spawn_support("openbox", ["openbox"], env={})
    assert sup._support_backoff["openbox"] == 1.0

    # Crash #1 respawn -> backoff advances from 1.0 -> 2.0
    sup._support_next_retry["openbox"] = 0.0
    await sup._supervise_support_daemons_once()
    assert sup._support_backoff["openbox"] == 2.0

    # Crash #2 respawn -> backoff advances from 2.0 -> 4.0
    sup._support_next_retry["openbox"] = 0.0
    await sup._supervise_support_daemons_once()
    assert sup._support_backoff["openbox"] == 4.0

    # Next respawn stays alive -> subsequent check resets backoff back to 1.0
    keep_alive = True
    sup._support_next_retry["openbox"] = 0.0
    await sup._supervise_support_daemons_once()
    await sup._supervise_support_daemons_once()
    assert sup._support_backoff["openbox"] == 1.0


def test_verify_wechat_runtime_deps_detects_missing_wayland_dlopen_and_ldd_gaps(tmp_path: Path) -> None:
    """verify_wechat_runtime_deps must fail when WeChat's Wayland/GLVND/Vulkan dlopen stubs or ELF DT_NEEDED are missing."""
    from wechat_box.process import WECHAT_REQUIRED_DLOPEN_SONAMES, verify_wechat_runtime_deps

    for must_have in (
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
    ):
        assert must_have in WECHAT_REQUIRED_DLOPEN_SONAMES

    fake_root = tmp_path / "wechat"
    appex_dir = fake_root / "RadiumWMPF" / "runtime"
    appex_dir.mkdir(parents=True)
    wechat_elf = fake_root / "wechat"
    appex_elf = appex_dir / "WeChatAppEx"
    wechat_elf.write_bytes(b"\x7fELF")
    appex_elf.write_bytes(b"\x7fELF")

    # 1. Simulate commit 4887d56 regression: libwayland-egl.so.1 & libwayland-cursor.so.0 missing in dlopen
    def _missing_wayland_dlopen(soname: str) -> None:
        if soname in {"libwayland-egl.so.1", "libwayland-cursor.so.0"}:
            raise OSError(f"{soname}: cannot open shared object file: No such file or directory")

    with pytest.raises(RuntimeError) as dl_exc:
        verify_wechat_runtime_deps(
            wechat_dir=fake_root,
            dlopen_fn=_missing_wayland_dlopen,
            ldd_runner=lambda _p: (0, "\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6\n"),
        )
    assert "libwayland-egl.so.1" in str(dl_exc.value)
    assert "libwayland-cursor.so.0" in str(dl_exc.value)

    # 2. Simulate WeChatAppEx missing libXcomposite.so.1 in ldd output
    def _ldd_missing_xcomposite(path: Path) -> tuple[int, str]:
        if path.name == "WeChatAppEx":
            return (0, "\tlibX11.so.6 => /lib/libX11.so.6\n\tlibXcomposite.so.1 => not found\n")
        return (0, "\tlibc.so.6 => /lib/libc.so.6\n")

    with pytest.raises(RuntimeError) as ldd_exc:
        verify_wechat_runtime_deps(
            wechat_dir=fake_root,
            dlopen_fn=lambda _s: None,
            ldd_runner=_ldd_missing_xcomposite,
        )
    assert "WeChatAppEx" in str(ldd_exc.value)
    assert "libXcomposite.so.1" in str(ldd_exc.value)

    # 3. Clean container: all dlopen stubs & ldd checks succeed
    checked_ldd: list[str] = []

    def _clean_ldd(path: Path) -> tuple[int, str]:
        checked_ldd.append(path.name)
        return (0, "\tlibc.so.6 => /lib/libc.so.6 (0x00007f0000000000)\n")

    verify_wechat_runtime_deps(
        wechat_dir=fake_root,
        dlopen_fn=lambda _s: None,
        ldd_runner=_clean_ldd,
    )
    assert checked_ldd == ["wechat", "WeChatAppEx"]


async def test_wechat_crash_drains_large_stderr_and_logs_fatal_stub_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When WeChat aborts after >128 KiB stderr, ProcessSupervisor must not deadlock and must log the fatal stderr tail."""
    marker_file = tmp_path / "attempt.txt"
    crash_script = tmp_path / "fake_wechat_abort.py"
    crash_script.write_text(
        "import pathlib, sys, time\n"
        f"marker = pathlib.Path({str(marker_file)!r})\n"
        "count = int(marker.read_text()) + 1 if marker.exists() else 1\n"
        "marker.write_text(str(count))\n"
        "if count == 1:\n"
        "    for i in range(1800):\n"
        "        sys.stderr.write(f'qt.qpa.note {i:04d} ' + ('Z' * 80) + '\\n')\n"
        "    sys.stderr.write('Wayland EGL stub: dlopen(libwayland-egl.so.1) failed: No such file or directory\\n')\n"
        "    sys.stderr.write('Wayland stub: initialization failed\\n')\n"
        "    sys.stderr.flush()\n"
        "    sys.exit(134)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    sup = ProcessSupervisor(
        SupervisorConfig(
            wechat_bin=sys.executable,
            wechat_home=tmp_path,
            restart_backoff_sec=0.05,
        )
    )
    monkeypatch.setattr("wechat_box.process.build_wechat_cmd", lambda _cfg: [sys.executable, str(crash_script)])

    with caplog.at_level(logging.WARNING, logger="wechat_box.process"):
        pid1 = await sup._spawn_wechat()
        assert pid1 is not None
        sup._watchdog_task = asyncio.create_task(sup._wechat_watchdog())
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if marker_file.exists() and marker_file.read_text().strip() == "2":
                    break
                await asyncio.sleep(0.05)
            assert marker_file.read_text().strip() == "2", "Watchdog did not respawn WeChat after stderr flood + crash"
        finally:
            await sup.stop()

    exit_warnings = [r.message for r in caplog.records if "WeChat process exited with code" in r.message]
    assert len(exit_warnings) >= 1
    assert "Wayland EGL stub: dlopen(libwayland-egl.so.1) failed" in exit_warnings[0]
    assert "Wayland stub: initialization failed" in exit_warnings[0]


async def test_wechat_watchdog_crash_loop_applies_exponential_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rapid back-to-back WeChat startup crashes must double restart backoff up to 30s instead of spinning at 2s."""
    sup = ProcessSupervisor(SupervisorConfig(restart_backoff_sec=2.0))
    slept_backoffs: list[float] = []
    spawned: list[_FakeProc] = []

    async def _fake_spawn_wechat() -> int:
        proc = _FakeProc(pid=9000 + len(spawned))
        spawned.append(proc)
        sup._wechat_proc = proc  # type: ignore[assignment]
        if len(spawned) <= 3:
            # First 3 spawns crash immediately on startup
            proc.finish(-6)
        return proc.pid

    orig_sleep = asyncio.sleep

    async def _record_sleep(delay: float) -> None:
        if delay >= 2.0:
            slept_backoffs.append(delay)
            await orig_sleep(0.005)
        else:
            await orig_sleep(min(delay, 0.01))

    sup._spawn_wechat = _fake_spawn_wechat  # type: ignore[method-assign]
    monkeypatch.setattr("wechat_box.process.asyncio.sleep", _record_sleep)

    await sup._spawn_wechat()
    sup._watchdog_task = asyncio.create_task(sup._wechat_watchdog())
    try:
        for _ in range(40):
            if len(spawned) >= 4:
                break
            await orig_sleep(0.01)
        assert len(spawned) == 4
        assert slept_backoffs[:3] == [2.0, 4.0, 8.0]
    finally:
        await sup.stop()


