"""TDD regression & optimization tests for 1-on-1 voice calls (语音通话).

Covers all 6 optimization areas:
1. Priority FIFO serialization of `call.*` SSE events + lock coverage preventing ghost ringing & stuck sessions.
2. Media WebSocket auto-reconnect + `404` orphan call teardown + downlink `pacat --record` self-healing respawn.
3. Zero first-word clipping on answer/dial + instant ringing for unbound callers + contact import RPC deduplication.
4. Native 48 kHz mono PulseAudio virtual devices + 20 ms (1920 B) downlink framing + jitter backlog trimming + pure-voice `MediaStream`.
5. VoIP window boilerplate peer-name filtering + shallow AT-SPI `click_voip_control` + Qt6 `get_description()` fallback + `transcribe_voice` lock release before DB wait.
6. Outbound `pending_*` mute persistence + busy second-call notification + `Type 50` missed-call 1-tap callback button.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import types as py_types
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_voip_calls import (
    FakeAtspi,
    FakeBotClient,
    FakeMTProtoAccount,
    FakeTgP2PDriver,
    FakeVoipMediaBackend,
    FakeWatcher,
    FakeX11,
    _make_main_and_voip_tree,
)
from test_voip_vcam import _FakeSubprocess

from tg_bridge.calls import CALL_CALLBACK_PREFIX, PyTgCallsP2PDriver
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeConfig, BridgeCore
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode, LinuxAtspiBackend, inspect_voip_window
from wechat_box.process import build_pulseaudio_setup_commands
from wechat_box.server import WeChatdServer
from wechat_box.ui_queue import UIQueue
from wechat_box.voip import LinuxVoipMediaBackend, VoipManager
from wechat_box.x11_input import JitterConfig

# ---------------------------------------------------------------------------
# 1. SSE `call.*` FIFO Serialization & Ghost-Session Prevention
# ---------------------------------------------------------------------------


async def test_sse_call_priority_fifo_prevents_ghost_ringing_and_stuck_session(tmp_path: Path) -> None:
    store = Store(tmp_path / "fifo.db")
    owner_id = 10001
    store.owner = owner_id
    bot = FakeBotClient()
    p2p_driver = FakeTgP2PDriver(connect_outcome="timeout")
    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", data_dir=tmp_path)
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=WeChatdClient(base_url="http://127.0.0.1:9", token="t"),
        bot=bot,
        user=FakeMTProtoAccount(owner_id, username="owner", phone="15550001111"),
        relay=FakeMTProtoAccount(20002, username="relay", phone="15550002222"),
        user_authorized=True,
        relay_authorized=True,
        call_driver=p2p_driver,
    )

    async def _slow_resolve_target(*_args: Any, **_kwargs: Any) -> tuple[int, int]:
        await asyncio.sleep(0.05)
        return (-20001, 0)

    core.resolve_target = _slow_resolve_target  # type: ignore[method-assign]

    try:
        # Submit back-to-back `call.offered` and `call.ended` (1s flash call / SSE reconnect replay)
        await core._dispatcher.submit(
            {
                "id": 1,
                "type": "call.offered",
                "timestamp": 0,
                "data": {
                    "call_id": "wxcall_flash1",
                    "thread_id": "wxid_alice",
                    "peer_name": "Alice",
                    "media": "voice",
                },
            }
        )
        await core._dispatcher.submit(
            {
                "id": 2,
                "type": "call.ended",
                "timestamp": 0,
                "data": {
                    "call_id": "wxcall_flash1",
                    "thread_id": "wxid_alice",
                    "reason": "cancelled",
                },
            }
        )
        await core._dispatcher.drain()
        await asyncio.sleep(0.05)

        # Call already ended -> active_session MUST be cleaned up, never stuck in `ringing_in`!
        assert core.calls.active_session is None

        # Subsequent call offer MUST succeed (not silently dropped as busy!)
        p2p_driver.connect_outcome = "declined"
        await core._dispatcher.submit(
            {
                "id": 3,
                "type": "call.offered",
                "timestamp": 0,
                "data": {
                    "call_id": "wxcall_second",
                    "thread_id": "wxid_alice",
                    "peer_name": "Alice",
                    "media": "voice",
                },
            }
        )
        await core._dispatcher.drain()
        for _ in range(30):
            if any(c for c in p2p_driver.connect_calls) and core.calls.active_session is None:
                break
            await asyncio.sleep(0.02)
        assert core.calls.active_session is None
    finally:
        await core.stop()
        await core.wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 2. Media WS Auto-Reconnect + Orphan Call Cleanup + Downlink `pacat` Respawn
# ---------------------------------------------------------------------------


async def test_media_ws_auto_reconnect_orphan_cleanup_and_downlink_pacat_self_heal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Part A: Downlink `pacat --record` crashes mid-call -> automatically respawns and yields next chunk
    pcm_chunk_1 = b"\x11\x22" * 960  # 1920 B (20 ms)
    pcm_chunk_2 = b"\x33\x44" * 960  # 1920 B (20 ms)
    pacat_spawns = 0

    async def _fake_pacat_exec(*cmd: str, **_kw: Any) -> _FakeSubprocess:
        nonlocal pacat_spawns
        pacat_spawns += 1
        proc = _FakeSubprocess(list(cmd))
        if pacat_spawns == 1:
            proc.stdout.feed(pcm_chunk_1)
            # Simulate PulseAudio restart causing EOF right after chunk 1
            await proc.stdout.set_eof()
            proc.returncode = 1
        else:
            proc.stdout.feed(pcm_chunk_2)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pacat" if name == "pacat" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_pacat_exec)

    backend = LinuxVoipMediaBackend()
    got_chunks: list[bytes] = []
    try:
        async for chunk in backend.iter_downlink_audio():
            got_chunks.append(chunk)
            if len(got_chunks) >= 2:
                break
    finally:
        await backend.close()

    assert pacat_spawns == 2
    assert got_chunks == [pcm_chunk_1, pcm_chunk_2]

    # Part B: E2E media WS unexpected drop -> auto-reconnects; then wechatd call disappears -> hangs up TG!
    watcher = FakeWatcher()
    in_win = AtspiNode(
        role="dialog",
        name="VoIP",
        bounds=(400, 80, 480, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你语音通话"),
            AtspiNode(role="push button", name="拒绝", actions=["click"]),
            AtspiNode(role="push button", name="接受", actions=["click"]),
            AtspiNode(role="push button", name="挂断", actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=in_win))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))

    ws_conn_count = 0

    def _make_media_backend() -> FakeVoipMediaBackend:
        nonlocal ws_conn_count
        ws_conn_count += 1
        fill = bytes([ws_conn_count]) * 960
        return FakeVoipMediaBackend(downlink_audio=[fill], downlink_video=[])

    voip = VoipManager(atspi=atspi, ui_queue=ui, watcher=watcher, media_backend_factory=_make_media_backend)
    server = WeChatdServer(
        token="ws-heal-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "ws_heal.db")
    owner_id = 10001
    store.owner = owner_id
    store.link("wxid_alice", -20001, "Alice")
    p2p_driver = FakeTgP2PDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="ws-heal-tok")
    core = BridgeCore(
        config=BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", data_dir=tmp_path),
        store=store,
        wechat=client,
        bot=FakeBotClient(),
        user=FakeMTProtoAccount(owner_id, username="owner", phone="15550001111"),
        relay=FakeMTProtoAccount(20002, username="relay", phone="15550002222"),
        user_authorized=True,
        relay_authorized=True,
        call_driver=p2p_driver,
    )

    try:
        await voip.poll_once()
        offered = watcher.get_events_after(0)[-1]
        await core.handle_event(offered)
        await asyncio.wait_for(p2p_driver.audio_received_event.wait(), timeout=3.0)
        assert ws_conn_count == 1

        # Simulate transient WS drop on server while call is still active
        p2p_driver.audio_received_event.clear()
        await voip._close_active_ws()
        await asyncio.wait_for(p2p_driver.audio_received_event.wait(), timeout=3.0)
        assert ws_conn_count >= 2
        assert any(pkt == bytes([2]) * 960 for _uid, pkt in p2p_driver.sent_audio)

        # Simulate wechat-box losing active call state without SSE `call.ended` reaching tg_bridge,
        # followed by WS close -> reconnect hits 404 and cleanly hangs up Telegram leg!
        voip._current = None
        await voip._close_active_ws()
        for _ in range(40):
            if core.calls.active_session is None:
                break
            await asyncio.sleep(0.05)
        assert core.calls.active_session is None
        assert owner_id in p2p_driver.left_users
    finally:
        await core.stop()
        await client.close()
        await server.stop()
        store.close()


# ---------------------------------------------------------------------------
# 3. Zero First-Word Clipping, Instant Unbound Ringing & Contact Sync Dedup
# ---------------------------------------------------------------------------


async def test_zero_first_word_clipping_instant_unbound_ring_and_contact_sync_dedup(tmp_path: Path) -> None:
    watcher = FakeWatcher()
    in_win = AtspiNode(
        role="dialog",
        name="VoIP",
        bounds=(400, 80, 480, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你语音通话"),
            AtspiNode(role="push button", name="拒绝", actions=["click"]),
            AtspiNode(role="push button", name="接受", actions=["click"]),
            AtspiNode(role="push button", name="挂断", actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=in_win))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    fake_media = FakeVoipMediaBackend(downlink_audio=[b"\x5a" * 960], downlink_video=[])
    voip = VoipManager(atspi=atspi, ui_queue=ui, watcher=watcher, media_backend_factory=lambda: fake_media)
    server = WeChatdServer(
        token="fast-ring-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "fast_ring.db")
    owner_id = 10001
    store.owner = owner_id
    # Notice: wxid_alice is intentionally NOT bound to any TG group yet!

    bot = FakeBotClient()
    edit_gate = asyncio.Event()
    orig_edit = bot.edit_message

    async def _blocked_edit_message(chat_id: int, msg_id: int, text: str, **kwargs: Any) -> Any:
        await edit_gate.wait()
        return await orig_edit(chat_id, msg_id, text, **kwargs)

    bot.edit_message = _blocked_edit_message  # type: ignore[method-assign]

    owner_user = FakeMTProtoAccount(owner_id, username="owner", phone="15550001111")
    relay_user = FakeMTProtoAccount(20002, username="relay", phone="15550002222")
    p2p_driver = FakeTgP2PDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="fast-ring-tok")
    core = BridgeCore(
        config=BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", data_dir=tmp_path),
        store=store,
        wechat=client,
        bot=bot,
        user=owner_user,
        relay=relay_user,
        user_authorized=True,
        relay_authorized=True,
        call_driver=p2p_driver,
    )

    # Simulate `resolve_target` blocking on 20s group-creation cooldown!
    route_gate = asyncio.Event()

    async def _blocked_resolve_target(*_args: Any, **_kwargs: Any) -> tuple[int, int]:
        await route_gate.wait()
        return (-20099, 0)

    core.resolve_target = _blocked_resolve_target  # type: ignore[method-assign]

    try:
        await core.calls.ensure_driver_ready()
        relay_imports_after_warmup = len(relay_user.requests)
        assert relay_imports_after_warmup == 1

        await voip.poll_once()
        offered = watcher.get_events_after(0)[-1]

        # Must NOT block on `resolve_target` (route_gate is closed!) AND must stream audio
        # immediately after `answer_call` even while `bot.edit_message` (edit_gate) is still blocked!
        offer_task = asyncio.create_task(core.handle_event(offered))
        await asyncio.wait_for(p2p_driver.connected_event.wait(), timeout=1.0)
        await asyncio.wait_for(p2p_driver.audio_received_event.wait(), timeout=1.0)
        assert p2p_driver.sent_audio[0] == (owner_id, b"\x5a" * 960)

        # `relay` did NOT redundantly re-import `owner`!
        assert len(relay_user.requests) == relay_imports_after_warmup
        owner_imports_first_call = len(owner_user.requests)

        edit_gate.set()
        route_gate.set()
        await offer_task
        await core.calls.hangup_active_call()

        # Second call from the exact same friend ("Alice", voice) -> skips redundant owner contact rename RPC too!
        await core.calls.sync_mutual_call_contacts(caller_label="微信·Alice 📞")
        assert len(relay_user.requests) == relay_imports_after_warmup
        assert len(owner_user.requests) == owner_imports_first_call
    finally:
        edit_gate.set()
        route_gate.set()
        await core.stop()
        await client.close()
        await server.stop()
        store.close()


# ---------------------------------------------------------------------------
# 4. PulseAudio 48kHz Mono, 20ms Downlink, Jitter Trim & Voice-Only MediaStream
# ---------------------------------------------------------------------------


async def test_pulseaudio_48khz_mono_20ms_audio_framing_drift_drop_and_voice_only_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Part A: Native 48kHz mono PulseAudio setup eliminates 44.1kHz stereo resampling
    cmds = build_pulseaudio_setup_commands(
        sink_name="wx_spk",
        source_name="wx_mic",
        output_sink_name="wx_voip_out",
    )
    null_sinks = [c for c in cmds if "module-null-sink" in c]
    assert len(null_sinks) == 2
    for ns in null_sinks:
        assert "format=s16le" in ns
        assert "rate=48000" in ns
        assert "channels=1" in ns
    remap_sources = [c for c in cmds if "module-remap-source" in c]
    assert len(remap_sources) == 1
    assert "rate=48000" in remap_sources[0]
    assert "channels=1" in remap_sources[0]

    # Part B: 20 ms (1920 B) downlink chunking, `--process-time-msec=10`, and uplink jitter backlog trim
    spawned: list[_FakeSubprocess] = []

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubprocess:
        proc = _FakeSubprocess(list(cmd))
        if "--record" in cmd:
            proc.stdout.feed(b"\x22" * 1920)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pacat" if name == "pacat" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    backend = LinuxVoipMediaBackend()
    try:
        async for chunk in backend.iter_downlink_audio():
            assert len(chunk) == 1920
            break
        assert any("--process-time-msec=10" in p.cmd for p in spawned if "--record" in p.cmd)

        # Simulate network jitter burst: stop worker auto-drain temporarily to inspect bounded queue trimming
        backend._audio_tx_task = asyncio.create_task(asyncio.sleep(10))
        for seq in range(40):
            await backend.write_uplink_audio(bytes([seq]) * 960)
        # Queue must NOT retain 25 stale frames (250ms+ lag); it must trim stale backlog and keep newest frames!
        assert backend._audio_tx_queue.qsize() <= 8
        remaining: list[int] = []
        while not backend._audio_tx_queue.empty():
            item = backend._audio_tx_queue.get_nowait()
            if item is not None:
                remaining.append(item[0])
        assert remaining[-1] == 39
    finally:
        await backend.close()

    # Part C: Pure voice call (`video=False`) must NOT pass non-None `video_parameters` to `MediaStream`
    recorded_streams: list[dict[str, Any]] = []

    class _FakeMediaStream:
        def __init__(self, media_path: Any, audio_parameters: Any = None, video_parameters: Any = None) -> None:
            recorded_streams.append(
                {
                    "media_path": media_path,
                    "audio_parameters": audio_parameters,
                    "video_parameters": video_parameters,
                }
            )

    class _FakePyTgCalls:
        def __init__(self, _client: Any) -> None:
            pass

        def on_update(self, _flt: Any = None) -> Callable[[Any], Any]:
            return lambda fn: fn

        async def start(self) -> None:
            pass

        async def play(self, _uid: int, stream: Any, config: Any = None) -> None:
            _ = (stream, config)

        async def record(self, _uid: int, _stream: Any) -> None:
            pass

    fake_ntg = py_types.ModuleType("ntgcalls")
    fake_ntg.VideoRotation = SimpleNamespace(  # type: ignore[attr-defined]
        VIDEO_ROTATION_0=0,
        VIDEO_ROTATION_90=90,
        VIDEO_ROTATION_180=180,
        VIDEO_ROTATION_270=270,
    )
    fake_pytg = py_types.ModuleType("pytgcalls")
    fake_pytg.PyTgCalls = _FakePyTgCalls  # type: ignore[attr-defined]
    fake_pytg.filters = SimpleNamespace(  # type: ignore[attr-defined]
        stream_frame=lambda *_a: None,
        chat_update=lambda *_a: None,
    )
    fake_exc = py_types.ModuleType("pytgcalls.exceptions")
    for ename in ("NotInCallError", "CallBusy", "CallDeclined", "CallDiscarded", "TimedOutAnswer"):
        setattr(fake_exc, ename, type(ename, (Exception,), {}))
    fake_types = py_types.ModuleType("pytgcalls.types")
    fake_types.ChatUpdate = SimpleNamespace(Status=SimpleNamespace(LEFT_CALL=1, INCOMING_CALL=2))  # type: ignore[attr-defined]
    fake_types.Device = SimpleNamespace(MICROPHONE=1, CAMERA=2)  # type: ignore[attr-defined]
    fake_types.Direction = SimpleNamespace(INCOMING=1)  # type: ignore[attr-defined]
    fake_types.Frame = SimpleNamespace(Info=lambda **kw: kw)  # type: ignore[attr-defined]
    fake_types.StreamFrames = object  # type: ignore[attr-defined]
    fake_types.CallConfig = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.ExternalMedia = SimpleNamespace(AUDIO=1, VIDEO=2)  # type: ignore[attr-defined]
    fake_types.MediaStream = _FakeMediaStream  # type: ignore[attr-defined]
    fake_types.RecordStream = lambda **kw: kw  # type: ignore[attr-defined]
    fake_raw = py_types.ModuleType("pytgcalls.types.raw")
    fake_raw.AudioParameters = lambda **kw: kw  # type: ignore[attr-defined]
    fake_raw.VideoParameters = lambda **kw: kw  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "ntgcalls", fake_ntg)
    monkeypatch.setitem(sys.modules, "pytgcalls", fake_pytg)
    monkeypatch.setitem(sys.modules, "pytgcalls.exceptions", fake_exc)
    monkeypatch.setitem(sys.modules, "pytgcalls.types", fake_types)
    monkeypatch.setitem(sys.modules, "pytgcalls.types.raw", fake_raw)

    drv = PyTgCallsP2PDriver(relay_client=object())
    assert await drv.connect_p2p(10001, video=False) == "connected"
    assert recorded_streams[-1]["video_parameters"] is None

    assert await drv.connect_p2p(10001, video=True, video_width=640, video_height=360, video_fps=15) == "connected"
    assert recorded_streams[-1]["video_parameters"] is not None


# ---------------------------------------------------------------------------
# 5. VoIP Window Peer-Name Filtering, Shallow Control Click, Description & STT Lock
# ---------------------------------------------------------------------------


async def test_voip_peer_name_noise_filter_shallow_control_click_atspi_description_and_stt_lock_release() -> None:
    # Part A: Container title "微信语音通话" & status labels "语音通话中"/"已静音"/"对方网络不佳" MUST NOT hijack peer_name
    noisy_voip_win = AtspiNode(
        role="window",
        name="微信语音通话",
        bounds=(420, 80, 360, 560),
        children=[
            AtspiNode(role="label", name="语音通话中"),
            AtspiNode(role="label", name="已静音"),
            AtspiNode(role="label", name="对方网络不佳"),
            AtspiNode(role="label", name="张三"),
            AtspiNode(role="label", name="00:35"),
            AtspiNode(role="push button", name="挂断", actions=["click"]),
        ],
    )
    snap = inspect_voip_window(AtspiNode(role="application", name="wechat", children=[noisy_voip_win]))
    assert snap.state == "connected"
    assert snap.peer_name == "张三"

    # Part B: `click_voip_control` uses shallow `get_voip_window_root()` even if full `get_wechat_root()` truncated VoIP
    ring_win = AtspiNode(
        role="dialog",
        name="语音通话",
        bounds=(420, 80, 360, 560),
        children=[
            AtspiNode(role="label", name="张三"),
            AtspiNode(role="label", name="邀请你语音通话"),
            AtspiNode(role="push button", name="接受", bounds=(660, 540, 60, 60), actions=["click"]),
        ],
    )

    class _TruncatedFullTreeAtspi(FakeAtspi):
        def get_wechat_root(self) -> AtspiNode | None:
            # Simulate 15,000-node budget exhausted by huge chat history before VoIP window
            return _make_main_and_voip_tree("张三", voip_window=None)

        def get_voip_window_root(self) -> AtspiNode | None:
            return AtspiNode(role="application", name="wechat", children=[ring_win])

    trunc_atspi = _TruncatedFullTreeAtspi()
    ui = UIQueue(
        atspi=trunc_atspi,
        x11=FakeX11(),
        watcher=FakeWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    ans_res = await ui.click_voip_control("answer")
    assert ans_res["ok"] is True
    assert ans_res["via"] == "atspi"
    assert "接受" in trunc_atspi.clicked

    # Part C: Qt6 icon-only button with empty `get_name()` falls back to `get_description()`
    class _DescOnlyAcc:
        def get_role_name(self) -> str:
            return "push button"

        def get_name(self) -> str:
            return ""

        def get_description(self) -> str:
            return "语音聊天"

        def get_text_iface(self) -> Any:
            return None

        def get_state_set(self) -> Any:
            return SimpleNamespace(get_states=lambda: ["visible", "showing"])

        def get_component_iface(self) -> Any:
            return SimpleNamespace(get_extents=lambda _c: SimpleNamespace(x=1110, y=585, width=32, height=32))

        def get_action_iface(self) -> Any:
            return None

        def get_child_count(self) -> int:
            return 0

    atspi_be = LinuxAtspiBackend()
    fake_atspi_mod = SimpleNamespace(CoordType=SimpleNamespace(SCREEN=0), state_get_name=lambda s: s)
    node = atspi_be._snapshot(_DescOnlyAcc(), fake_atspi_mod, depth=0, budget=[10])
    assert node.name == "语音聊天"

    # Part D: `transcribe_voice` releases `UIQueue._lock` right after clicking context menu, BEFORE waiting 25s on DB!
    stt_db_entered = asyncio.Event()
    stt_db_release = asyncio.Event()

    class _SlowSttWatcher(FakeWatcher):
        def inspect_voice_message(self, thread_id: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, Any]:
            _ = (msg_uid, svr_id)
            return {
                "thread_id": thread_id,
                "local_id": 10,
                "svr_id": "90010",
                "is_voice": True,
                "is_outbound": False,
                "side_offset": 0,
                "total_offset": 0,
                "duration_sec": 5,
                "transcript": None,
            }

        async def wait_for_voice_transcript(
            self,
            _thread_id: str,
            _local_id: int,
            *,
            timeout: float = 25.0,
        ) -> dict[str, Any]:
            _ = timeout
            stt_db_entered.set()
            await stt_db_release.wait()
            return {"status": "done", "text": "你好世界"}

    voice_bubble = AtspiNode(role="list item", name="语音 5秒", bounds=(400, 500, 120, 40))
    stt_popup = AtspiNode(
        role="popup menu",
        name="context",
        bounds=(425, 515, 90, 36),
        children=[AtspiNode(role="menu item", name="转文字", bounds=(430, 520, 80, 28), actions=["click"])],
    )
    stt_tree = _make_main_and_voip_tree("张三", voip_window=ring_win, extra_chat_bubbles=[voice_bubble, stt_popup])
    stt_atspi = FakeAtspi(stt_tree)
    stt_ui = UIQueue(
        atspi=stt_atspi,
        x11=FakeX11(),
        watcher=_SlowSttWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )

    stt_task = asyncio.create_task(stt_ui.transcribe_voice("wxid_bob", msg_uid="wxid_bob:10"))
    await asyncio.wait_for(stt_db_entered.wait(), timeout=1.0)

    # While `transcribe_voice` is waiting on WCDB, answering a VoIP call MUST NOT block!
    ans_during_stt = await asyncio.wait_for(stt_ui.click_voip_control("answer"), timeout=0.5)
    assert ans_during_stt["ok"] is True

    stt_db_release.set()
    stt_out = await stt_task
    assert stt_out["text"] == "你好世界"


# ---------------------------------------------------------------------------
# 6. Outbound Pending Mute Sync, Busy Call Notice & Missed-Call Callback Button
# ---------------------------------------------------------------------------


async def test_outbound_pending_mute_sync_busy_call_notice_and_missed_call_callback_button(tmp_path: Path) -> None:
    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice"))
    x11 = FakeX11()
    ui = UIQueue(atspi=atspi, x11=x11, watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    fake_media = FakeVoipMediaBackend(downlink_audio=[], downlink_video=[])
    voip = VoipManager(atspi=atspi, ui_queue=ui, watcher=watcher, media_backend_factory=lambda: fake_media)

    def _on_click(node: AtspiNode) -> None:
        if node.display_text == "语音聊天":
            dial_win = AtspiNode(
                role="window",
                name="语音通话",
                bounds=(440, 100, 360, 560),
                children=[
                    AtspiNode(role="label", name="Alice"),
                    AtspiNode(role="label", name="正在等待对方接受邀请..."),
                    AtspiNode(role="push button", name="取消", actions=["click"]),
                ],
            )
            atspi.root = _make_main_and_voip_tree("Alice", voip_window=dial_win)

    atspi.on_click = _on_click
    server = WeChatdServer(
        token="ux-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "ux.db")
    owner_id = 10001
    alice_chat = -20001
    bob_chat = -20002
    store.owner = owner_id
    store.link("wxid_alice", alice_chat, "Alice")
    store.link("wxid_bob", bob_chat, "张三")

    bot = FakeBotClient()
    connect_gate = asyncio.Event()

    class _GatedDriver(FakeTgP2PDriver):
        async def connect_p2p(self, user_id: int, **kwargs: Any) -> str:
            self.connect_calls.append({"user_id": user_id, **kwargs})
            self.connected_event.set()
            await connect_gate.wait()
            return self.connect_outcome

    p2p_driver = _GatedDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="ux-tok")
    core = BridgeCore(
        config=BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", data_dir=tmp_path),
        store=store,
        wechat=client,
        bot=bot,
        user=FakeMTProtoAccount(owner_id, username="owner", phone="15550001111"),
        relay=FakeMTProtoAccount(20002, username="relay", phone="15550002222"),
        user_authorized=True,
        relay_authorized=True,
        call_driver=p2p_driver,
    )

    try:
        # Part A: Start outbound call -> mute while `call_id` is still `pending_*` -> release TG answer ->
        # verify mute persists on BOTH `sess.muted` and `wechatd` even after `call.updated`!
        out_res = await core.calls.start_outbound_call(
            thread_id="wxid_alice",
            peer_name="Alice",
            media="voice",
            notify_chat_id=alice_chat,
        )
        assert out_res["ok"] is True
        pending_id = out_res["call_id"]
        assert pending_id.startswith("pending_")
        await asyncio.wait_for(p2p_driver.connected_event.wait(), timeout=2.0)

        await core.calls.handle_callback(
            f"{CALL_CALLBACK_PREFIX}mute:{pending_id}",
            sender_id=owner_id,
            chat_id=alice_chat,
            msg_id=101,
        )
        assert core.calls.active_session is not None
        assert core.calls.active_session.muted is True

        connect_gate.set()
        for _ in range(40):
            if voip.current_call is not None:
                break
            await asyncio.sleep(0.03)
        assert voip.current_call is not None
        real_id = voip.current_call.call_id

        # Deliver `call.updated` from wechatd -> MUST NOT wipe `muted=True`!
        for ev in watcher.get_events_after(0):
            if ev["type"] == "call.updated":
                await core.handle_event(ev)
        assert core.calls.active_session is not None
        assert core.calls.active_session.call_id == real_id
        assert core.calls.active_session.muted is True
        assert voip.current_call.muted is True

        # Part B: Second incoming call from Bob while busy with Alice -> sends silent busy notice to Bob's chat!
        sent_before_busy = len(bot.sent)
        await core.calls.on_call_offered(
            {
                "call_id": "wxcall_bob_busy",
                "thread_id": "wxid_bob",
                "peer_name": "张三",
                "media": "voice",
            }
        )
        assert core.calls.active_session.call_id == real_id
        busy_msgs = [m for m in bot.sent[sent_before_busy:] if m["chat_id"] == bob_chat]
        assert len(busy_msgs) == 1
        assert "占线" in busy_msgs[0]["text"] or "来电" in busy_msgs[0]["text"]

        await core.calls.hangup_active_call()

        # Part C: Inbound `Type 50` 1-on-1 missed voice call record attaches a 1-tap callback button!
        sent_before_rec = len(bot.sent)
        await core.handle_event(
            {
                "id": 99,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_bob:88",
                    "thread_id": "wxid_bob",
                    "is_group": False,
                    "is_official_account": False,
                    "local_id": 88,
                    "svr_id": "880088",
                    "create_time": 1700000000,
                    "is_sender": False,
                    "sender_id": "wxid_bob",
                    "sender_name": "张三",
                    "msg_type": "call",
                    "text": "[语音通话] 对方已取消",
                    "call": {
                        "media": "voice",
                        "status": "cancelled",
                        "duration_text": "",
                        "text": "对方已取消",
                    },
                },
            }
        )
        rec_msgs = [m for m in bot.sent[sent_before_rec:] if m["chat_id"] == bob_chat]
        assert len(rec_msgs) == 1
        buttons = rec_msgs[0].get("buttons")
        assert buttons, "Expected 1-tap callback inline button on 1-on-1 missed/cancelled call record"
        btn_obj = buttons[0][0]
        raw_cb = (
            getattr(btn_obj, "data", None)
            or getattr(getattr(btn_obj, "type", None), "data", None)
            or getattr(getattr(btn_obj, "button", None), "data", b"")
        )
        cb_data = raw_cb.decode("utf-8") if isinstance(raw_cb, bytes) else str(raw_cb)

        # Clicking that callback button initiates an outbound voice call to `wxid_bob`!
        p2p_driver.connected_event.clear()
        connect_gate.clear()
        atspi.root = _make_main_and_voip_tree("张三")
        if cb_data.startswith(CALL_CALLBACK_PREFIX):
            await core.calls.handle_callback(cb_data, sender_id=owner_id, chat_id=bob_chat, msg_id=rec_msgs[0]["id"])
        else:
            await core.commands.handle_ui_callback(
                cb_data,
                sender_id=owner_id,
                chat_id=bob_chat,
                msg_id=rec_msgs[0]["id"],
            )
        await asyncio.wait_for(p2p_driver.connected_event.wait(), timeout=2.0)
        assert core.calls.active_session is not None
        assert core.calls.active_session.thread_id == "wxid_bob"
        assert core.calls.active_session.media == "voice"
    finally:
        connect_gate.set()
        await core.stop()
        await client.close()
        await server.stop()
        store.close()
