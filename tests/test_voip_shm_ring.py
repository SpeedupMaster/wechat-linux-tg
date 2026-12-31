"""Regression and protocol tests for VoIP SHM ring v2 (seqlock + backpressure),
decoupled downlink audio/video pumping, and zero-copy frame packing/unpacking.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests.test_voip_calls import (
    FakeAtspi,
    FakeBotClient,
    FakeMTProtoAccount,
    FakeTgP2PDriver,
    FakeVoipMediaBackend,
    FakeWatcher,
    FakeX11,
    _make_main_and_voip_tree,
)
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeConfig, BridgeCore
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode
from wechat_box.server import WeChatdServer
from wechat_box.ui_queue import UIQueue
from wechat_box.voip import VoipManager
from wechat_box.x11_input import JitterConfig

# 640x360 and 360x640 have the exact same I420 byte size (345,600 bytes), so
# byte-length checks alone cannot catch orientation mismatch on slot overwrite.
LANDSCAPE_DIMS = (640, 360)
PORTRAIT_DIMS = (360, 640)
FRAME_BYTES_360P = (640 * 360 * 3) // 2


def _make_incoming_video_win() -> AtspiNode:
    return AtspiNode(
        role="dialog",
        name="VoIP",
        bounds=(400, 80, 480, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="拒绝", bounds=(450, 580, 64, 64), actions=["click"]),
            AtspiNode(role="push button", name="接受", bounds=(760, 580, 64, 64), actions=["click"]),
            AtspiNode(role="push button", name="挂断", bounds=(605, 580, 64, 64), actions=["click"]),
        ],
    )


def _make_fake_sup(*, vcam: bool = True) -> Any:
    return SimpleNamespace(
        is_wechat_running=True,
        virtual_mic_ready=True,
        virtual_spk_ready=True,
        virtual_cam_ready=vcam,
        resolved_v4l2_device="/dev/video0" if vcam else "",
    )


async def test_downlink_shm_ring_no_overwrite_or_wrong_dims_on_slow_reader(tmp_path: Path) -> None:
    """When writer emits a burst of frames (including 640x360 -> 360x640 same-size flip)
    faster than the reader processes them, the reader must NEVER deliver a frame whose
    bytes belong to a different/overwritten frame or wrong orientation.
    """
    shm_dir = tmp_path / "shm_dl"
    shm_dir.mkdir()

    # Frame catalog: fill byte -> expected (width, height)
    frames_spec: list[tuple[int, int, int]] = [
        (640, 360, 0x11),
        (640, 360, 0x22),
        (360, 640, 0x33),
        (360, 640, 0x44),
        (640, 360, 0x55),
        (360, 640, 0x66),
    ]
    expected_dims = {fill: (w, h) for w, h, fill in frames_spec}
    downlink_frames = [(w, h, bytes([fill]) * FRAME_BYTES_360P) for w, h, fill in frames_spec]

    all_yielded = asyncio.Event()
    first_video_entered = asyncio.Event()
    release_video = asyncio.Event()

    class _BurstShmBackend(FakeVoipMediaBackend):
        async def iter_downlink_video(
            self,
            _bounds_fn: Callable[[], tuple[int, int, int, int]],
        ) -> AsyncIterator[tuple[int, int, bytes]]:
            # Wait briefly so SHM ack is processed before emitting frames
            await asyncio.sleep(0.05)
            # Emit frame 1 so the reader enters send_video and pauses on release_video
            yield self.downlink_video[0]
            await asyncio.wait_for(first_video_entered.wait(), timeout=3.0)
            # Now burst frames 2..N rapidly while the reader is blocked on frame 1
            for item in self.downlink_video[1:]:
                yield item
                await asyncio.sleep(0)
            all_yielded.set()
            while not self.closed:
                await asyncio.sleep(0.05)

    class _SlowFirstFrameDriver(FakeTgP2PDriver):
        async def send_video(self, user_id: int, width: int, height: int, i420_bytes: bytes) -> None:
            if not first_video_entered.is_set():
                first_video_entered.set()
                await release_video.wait()
            await super().send_video(user_id, width, height, i420_bytes)

    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=_make_incoming_video_win()))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    backend = _BurstShmBackend(downlink_audio=[], downlink_video=downlink_frames)
    fake_sup = _make_fake_sup(vcam=True)
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: backend,
        video_quality="360p",
        auto_orientation=True,
        shm_dir=shm_dir,
    )
    server = WeChatdServer(
        token="dl-race-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        supervisor=fake_sup,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "bridge.db")
    owner_id = 10001
    store.owner = owner_id
    store.link("wxid_alice", -20001, "Alice")
    driver = _SlowFirstFrameDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="dl-race-tok")
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        data_dir=tmp_path,
        call_relay_enabled=True,
        voip_video_quality="360p",
        voip_auto_orientation=True,
    )
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=client,
        bot=FakeBotClient(),
        user=FakeMTProtoAccount(owner_id, username="owner", phone="15550001111"),
        relay=FakeMTProtoAccount(20002, username="relay", phone="15550002222"),
        user_authorized=True,
        relay_authorized=True,
        call_driver=driver,
    )
    sse_task = asyncio.create_task(core.run_sse_loop())
    try:
        await voip.poll_once()
        await asyncio.wait_for(driver.connected_event.wait(), timeout=3.0)
        await asyncio.wait_for(all_yielded.wait(), timeout=3.0)
        # Give server WS sends a tick to flush into the socket buffer
        await asyncio.sleep(0.05)
        release_video.set()
        await asyncio.sleep(0.15)

        assert len(driver.sent_video) >= 2
        for _uid, w, h, data in driver.sent_video:
            assert len(data) == FRAME_BYTES_360P
            fill = data[0]
            # Must not be torn (mixed bytes from two frames)
            assert data == bytes([fill]) * FRAME_BYTES_360P
            # Dimensions must match the frame's true orientation
            assert (w, h) == expected_dims[fill], (
                f"Corrupted/overwritten SHM frame: header says {w}x{h} "
                f"but payload 0x{fill:02x} belongs to {expected_dims[fill]}"
            )
    finally:
        release_video.set()
        await core.stop()
        sse_task.cancel()
        try:
            await sse_task
        except asyncio.CancelledError:
            pass
        await client.close()
        await server.stop()
        store.close()


async def test_uplink_shm_ring_no_overwrite_or_wrong_dims_on_slow_wechatd(tmp_path: Path) -> None:
    """When tg-bridge sends a burst of uplink frames (including 640x360 -> 360x640 flip)
    while wechatd's uplink sink is slow, wechatd must never receive overwritten/mismatched frames.
    """
    shm_dir = tmp_path / "shm_ul"
    shm_dir.mkdir()

    frames_spec: list[tuple[int, int, int, int]] = [
        (640, 360, 0, 0xA1),
        (640, 360, 0, 0xA2),
        (360, 640, 90, 0xA3),
        (360, 640, 90, 0xA4),
        (640, 360, 180, 0xA5),
        (360, 640, 270, 0xA6),
    ]
    expected_meta = {fill: (w, h, rot) for w, h, rot, fill in frames_spec}

    first_ul_entered = asyncio.Event()
    release_ul = asyncio.Event()

    class _SlowUplinkBackend(FakeVoipMediaBackend):
        async def write_uplink_video(self, width: int, height: int, rotation: int, i420_bytes: bytes) -> None:
            if not first_ul_entered.is_set():
                first_ul_entered.set()
                await release_ul.wait()
            await super().write_uplink_video(width, height, rotation, i420_bytes)

    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=_make_incoming_video_win()))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    backend = _SlowUplinkBackend(downlink_audio=[], downlink_video=[])
    fake_sup = _make_fake_sup(vcam=True)
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: backend,
        video_quality="360p",
        auto_orientation=True,
        shm_dir=shm_dir,
    )
    server = WeChatdServer(
        token="ul-race-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        supervisor=fake_sup,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "bridge.db")
    owner_id = 10001
    store.owner = owner_id
    store.link("wxid_alice", -20001, "Alice")
    driver = FakeTgP2PDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="ul-race-tok")
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        data_dir=tmp_path,
        call_relay_enabled=True,
        voip_video_quality="360p",
        voip_auto_orientation=True,
    )
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=client,
        bot=FakeBotClient(),
        user=FakeMTProtoAccount(owner_id, username="owner", phone="15550001111"),
        relay=FakeMTProtoAccount(20002, username="relay", phone="15550002222"),
        user_authorized=True,
        relay_authorized=True,
        call_driver=driver,
    )
    sse_task = asyncio.create_task(core.run_sse_loop())
    try:
        await voip.poll_once()
        await asyncio.wait_for(driver.connected_event.wait(), timeout=3.0)

        # Wait for SHM to attach on the bridge session
        for _ in range(50):
            sess = core.calls.active_session
            if sess is not None and sess.shm_mm is not None:
                break
            await asyncio.sleep(0.02)
        sess = core.calls.active_session
        assert sess is not None and sess.shm_mm is not None

        # Send frame 1 and wait until wechatd enters write_uplink_video (blocking on release_ul)
        w0, h0, r0, f0 = frames_spec[0]
        await driver.simulate_owner_camera(owner_id, w0, h0, r0, bytes([f0]) * FRAME_BYTES_360P)
        await asyncio.wait_for(first_ul_entered.wait(), timeout=3.0)

        # Burst frames 2..6 while wechatd is blocked on frame 1
        for w, h, rot, fill in frames_spec[1:]:
            sess.last_ul_video_ts = (sess.last_ul_video_ts or time.monotonic()) - 1.0
            await driver.simulate_owner_camera(owner_id, w, h, rot, bytes([fill]) * FRAME_BYTES_360P)

        await asyncio.sleep(0.05)
        release_ul.set()
        await asyncio.sleep(0.15)

        assert len(backend.uplink_video) >= 2
        for w, h, rot, data in backend.uplink_video:
            assert len(data) == FRAME_BYTES_360P
            fill = data[0]
            assert data == bytes([fill]) * FRAME_BYTES_360P
            assert (w, h, rot) == expected_meta[fill], (
                f"Corrupted/overwritten uplink SHM frame: header says {(w, h, rot)} "
                f"but payload 0x{fill:02x} belongs to {expected_meta[fill]}"
            )
    finally:
        release_ul.set()
        await core.stop()
        sse_task.cancel()
        try:
            await sse_task
        except asyncio.CancelledError:
            pass
        await client.close()
        await server.stop()
        store.close()


async def test_tg_bridge_slow_send_video_does_not_block_audio_and_keeps_latest_video(tmp_path: Path) -> None:
    """In tg_bridge.calls._pump_wechat_media_ws, a slow drv.send_video must NOT block
    subsequent drv.send_audio calls, and queued video must drop stale frames (maxsize=1,
    latest frame wins).
    """
    first_video_started = asyncio.Event()
    release_video = asyncio.Event()
    all_audio_received = asyncio.Event()
    expected_audio_count = 5

    v_frames = [(240, 426, bytes([0x10 + i]) * ((240 * 426 * 3) // 2)) for i in range(5)]
    a_frames = [bytes([0x80 + i]) * 960 for i in range(expected_audio_count)]

    class _InterleavedBackend(FakeVoipMediaBackend):
        async def iter_downlink_video(
            self,
            _bounds_fn: Callable[[], tuple[int, int, int, int]],
        ) -> AsyncIterator[tuple[int, int, bytes]]:
            # Emit v0 first so driver blocks in send_video
            yield v_frames[0]
            await asyncio.wait_for(first_video_started.wait(), timeout=3.0)
            # Then emit v1..v4 while send_video(v0) is still blocked
            for vf in v_frames[1:]:
                yield vf
                await asyncio.sleep(0.005)
            while not self.closed:
                await asyncio.sleep(0.05)

        async def iter_downlink_audio(self) -> AsyncIterator[bytes]:
            # Wait until send_video(v0) is actively blocked, then send 5 audio frames
            await asyncio.wait_for(first_video_started.wait(), timeout=3.0)
            for af in a_frames:
                yield af
                await asyncio.sleep(0.005)
            while not self.closed:
                await asyncio.sleep(0.05)

    class _SlowVideoDriver(FakeTgP2PDriver):
        async def send_audio(self, user_id: int, pcm_bytes: bytes) -> None:
            await super().send_audio(user_id, pcm_bytes)
            if len(self.sent_audio) >= expected_audio_count:
                all_audio_received.set()

        async def send_video(self, user_id: int, width: int, height: int, i420_bytes: bytes) -> None:
            if not first_video_started.is_set():
                first_video_started.set()
                await release_video.wait()
            await super().send_video(user_id, width, height, i420_bytes)

    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=_make_incoming_video_win()))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    backend = _InterleavedBackend(downlink_audio=[], downlink_video=[])
    fake_sup = _make_fake_sup(vcam=False)
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: backend,
        video_quality="240p",
        auto_orientation=True,
        shm_dir=None,  # inline WS video also tests decoupled queue directly
    )
    server = WeChatdServer(
        token="decouple-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        supervisor=fake_sup,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "bridge.db")
    owner_id = 10001
    store.owner = owner_id
    store.link("wxid_alice", -20001, "Alice")
    driver = _SlowVideoDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="decouple-tok")
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        data_dir=tmp_path,
        call_relay_enabled=True,
        voip_video_quality="240p",
        voip_auto_orientation=True,
    )
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=client,
        bot=FakeBotClient(),
        user=FakeMTProtoAccount(owner_id, username="owner", phone="15550001111"),
        relay=FakeMTProtoAccount(20002, username="relay", phone="15550002222"),
        user_authorized=True,
        relay_authorized=True,
        call_driver=driver,
    )
    sse_task = asyncio.create_task(core.run_sse_loop())
    try:
        await voip.poll_once()
        await asyncio.wait_for(driver.connected_event.wait(), timeout=3.0)

        # ALL 5 audio frames MUST arrive while send_video(v0) is STILL blocked!
        await asyncio.wait_for(all_audio_received.wait(), timeout=1.0)
        assert [pcm for _uid, pcm in driver.sent_audio] == a_frames

        # Now unblock send_video and let the latest frame drain
        await asyncio.sleep(0.05)
        release_video.set()
        for _ in range(40):
            if len(driver.sent_video) >= 2:
                break
            await asyncio.sleep(0.02)

        # v0 finished, and only the LATEST queued frame (v4) should follow (v1..v3 evicted)
        assert driver.sent_video[0] == (owner_id, 240, 426, v_frames[0][2])
        assert driver.sent_video[-1] == (owner_id, 240, 426, v_frames[-1][2])
        assert len(driver.sent_video) == 2

        # Hangup cleans up the background video sender task
        sess = core.calls.active_session
        assert sess is not None
        await driver.simulate_owner_hangup(owner_id)
        for _ in range(30):
            if core.calls.active_session is None:
                break
            await asyncio.sleep(0.02)
        assert core.calls.active_session is None
        video_task = getattr(sess, "dl_video_task", None)
        assert video_task is None or video_task.done()
    finally:
        release_video.set()
        await core.stop()
        sse_task.cancel()
        try:
            await sse_task
        except asyncio.CancelledError:
            pass
        await client.close()
        await server.stop()
        store.close()


def test_shm_v2_seqlock_tear_overwrite_orientation_and_bounds() -> None:
    """Verify seqlock slot read/write detects odd mid-write, overwrite, concurrent tear
    during payload copy, portrait/landscape mismatch, and slot bounds across both modules.
    """
    from tg_bridge.calls import (
        VOIP_SHM_SEQLOCK_STRUCT as TG_SEQLOCK,
    )
    from tg_bridge.calls import (
        VOIP_SHM_SLOT_HDR_SIZE as TG_HDR_SIZE,
    )
    from tg_bridge.calls import (
        read_shm_slot_v2 as tg_read_slot,
    )
    from tg_bridge.calls import (
        write_shm_slot_v2 as tg_write_slot,
    )
    from wechat_box.voip import (
        VOIP_SHM_SLOT_HDR_SIZE,
        VOIP_SHM_SLOT_SIZE,
        read_shm_slot_v2,
        write_shm_slot_v2,
    )

    assert TG_HDR_SIZE == VOIP_SHM_SLOT_HDR_SIZE == 16
    slot_size = VOIP_SHM_SLOT_SIZE
    buf = bytearray(slot_size * 4)

    f_land = bytes([0x11]) * FRAME_BYTES_360P
    f_port = bytes([0x22]) * FRAME_BYTES_360P

    # 1. Cross-module write/read roundtrip
    assert write_shm_slot_v2(buf, 0, slot_size, seq=1, width=640, height=360, payload=f_land)
    assert (
        tg_read_slot(
            buf,
            0,
            slot_size,
            expected_seq=1,
            width=640,
            height=360,
            frame_len=FRAME_BYTES_360P,
            allowed_slots=(0, 1, 2, 3),
        )
        == f_land
    )

    # 2. Same byte-size orientation mismatch (640x360 vs 360x640) is rejected
    assert (
        tg_read_slot(
            buf,
            0,
            slot_size,
            expected_seq=1,
            width=360,
            height=640,
            frame_len=FRAME_BYTES_360P,
            allowed_slots=(0, 1, 2, 3),
        )
        is None
    )

    # 3. Overwritten slot with newer seq rejects stale pointer (seq=1)
    assert tg_write_slot(buf, 0, slot_size, seq=5, width=360, height=640, payload=f_port)
    assert (
        read_shm_slot_v2(
            buf,
            0,
            slot_size,
            expected_seq=1,
            width=640,
            height=360,
            frame_len=FRAME_BYTES_360P,
            allowed_slots=(0, 1, 2, 3),
        )
        is None
    )
    assert (
        read_shm_slot_v2(
            buf,
            0,
            slot_size,
            expected_seq=5,
            width=360,
            height=640,
            frame_len=FRAME_BYTES_360P,
            allowed_slots=(0, 1, 2, 3),
        )
        == f_port
    )

    # 4. Mid-write odd seqlock is rejected
    TG_SEQLOCK.pack_into(buf, 0, (5 << 1) | 1)
    assert (
        tg_read_slot(
            buf,
            0,
            slot_size,
            expected_seq=5,
            width=360,
            height=640,
            frame_len=FRAME_BYTES_360P,
        )
        is None
    )

    # 5. Concurrent overwrite DURING payload copy is caught by post-copy seqlock re-read
    class _TearingBuffer(bytearray):
        def __getitem__(self, key: Any) -> Any:
            if isinstance(key, slice):
                # Simulate writer starting seq=6 right while reader copies payload bytes
                TG_SEQLOCK.pack_into(self, 0, (6 << 1) | 1)
            return super().__getitem__(key)

    tbuf = _TearingBuffer(slot_size)
    assert write_shm_slot_v2(tbuf, 0, slot_size, seq=5, width=640, height=360, payload=f_land)
    assert (
        tg_read_slot(
            tbuf,
            0,
            slot_size,
            expected_seq=5,
            width=640,
            height=360,
            frame_len=FRAME_BYTES_360P,
        )
        is None
    )

    # 6. Disallowed slot index / unaligned offset rejected
    assert (
        read_shm_slot_v2(
            buf,
            slot_size * 2,
            slot_size,
            expected_seq=5,
            width=360,
            height=640,
            frame_len=FRAME_BYTES_360P,
            allowed_slots=(0, 1),
        )
        is None
    )
    assert (
        read_shm_slot_v2(
            buf,
            8,
            slot_size,
            expected_seq=5,
            width=360,
            height=640,
            frame_len=FRAME_BYTES_360P,
            allowed_slots=(0, 1),
        )
        is None
    )


async def test_shm_v2_wire_backpressure_and_resume_on_consumed_seq(tmp_path: Path) -> None:
    """Wire-level v2 test: when a slow WS client does not read/ack slots, wechatd must stop
    at len(dl_slots)=4 frames without overwriting slot 0, and resume once dl_consumed_seq advances.
    """
    import mmap
    import os

    import aiohttp

    from tg_bridge.calls import (
        VOIP_KIND_VIDEO_SHM,
        VOIP_SHM_PTR_V2_STRUCT,
        read_shm_slot_v2,
        write_shm_consumed_seq,
    )
    from wechat_box.voip import unpack_voip_frame

    shm_dir = tmp_path / "shm_bp"
    shm_dir.mkdir()

    ack_gate = asyncio.Event()
    resume_gate = asyncio.Event()
    burst_done = asyncio.Event()

    frames_burst = [
        (640, 360, bytes([0x11]) * FRAME_BYTES_360P),
        (640, 360, bytes([0x22]) * FRAME_BYTES_360P),
        (360, 640, bytes([0x33]) * FRAME_BYTES_360P),
        (360, 640, bytes([0x44]) * FRAME_BYTES_360P),
        (640, 360, bytes([0x55]) * FRAME_BYTES_360P),
        (360, 640, bytes([0x66]) * FRAME_BYTES_360P),
    ]
    frames_after = [
        (640, 360, bytes([0x77]) * FRAME_BYTES_360P),
        (360, 640, bytes([0x88]) * FRAME_BYTES_360P),
    ]

    class _BackpressureBackend(FakeVoipMediaBackend):
        async def iter_downlink_video(
            self,
            _bounds_fn: Callable[[], tuple[int, int, int, int]],
        ) -> AsyncIterator[tuple[int, int, bytes]]:
            await ack_gate.wait()
            for item in frames_burst:
                yield item
                await asyncio.sleep(0)
            burst_done.set()
            await resume_gate.wait()
            for item in frames_after:
                yield item
                await asyncio.sleep(0.01)
            while not self.closed:
                await asyncio.sleep(0.05)

    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=_make_incoming_video_win()))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    backend = _BackpressureBackend(downlink_audio=[], downlink_video=[])
    fake_sup = _make_fake_sup(vcam=True)
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: backend,
        video_quality="360p",
        auto_orientation=True,
        shm_dir=shm_dir,
    )
    server = WeChatdServer(
        token="bp-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        supervisor=fake_sup,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    try:
        await voip.poll_once()
        assert voip.current_call is not None
        call_id = voip.current_call.call_id

        ws_url = f"http://127.0.0.1:{server.bound_port}/v1/calls/{call_id}/media"
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(ws_url, headers={"Authorization": "Bearer bp-tok"}) as ws,
        ):
            ready = await ws.receive_json()
            shm_meta = ready["shm"]
            assert shm_meta["version"] == 2
            assert shm_meta["header_size"] == 16
            assert shm_meta["dl_slots"] == [0, 1, 2, 3]
            assert shm_meta["ul_slots"] == [4, 5, 6, 7]
            slot_size = int(shm_meta["slot_size"])
            ctrl_offset = int(shm_meta["ctrl_offset"])
            ctrl_size = int(shm_meta["ctrl_size"])
            assert ctrl_offset == slot_size * 8
            assert ctrl_size >= 16

            fd = os.open(shm_meta["path"], os.O_RDWR)
            try:
                mm = mmap.mmap(fd, ctrl_offset + ctrl_size, access=mmap.ACCESS_WRITE)
            finally:
                os.close(fd)

            try:
                await ws.send_json({"type": "media.shm_ack", "version": 2})
                await asyncio.sleep(0.03)
                # Let server emit all 6 burst frames BEFORE client reads even the first pointer!
                ack_gate.set()
                await asyncio.wait_for(burst_done.wait(), timeout=3.0)
                await asyncio.sleep(0.05)

                # Exactly 4 frames (ring capacity) should have been written without overwriting slot 0
                got_burst: list[tuple[int, int, bytes]] = []
                for idx in range(4):
                    msg = await ws.receive(timeout=2.0)
                    assert msg.type == aiohttp.WSMsgType.BINARY
                    assert len(msg.data) == 24  # 8B header + 16B v2 ptr
                    kind, w, h, _rot, payload = unpack_voip_frame(msg.data)
                    assert kind == VOIP_KIND_VIDEO_SHM
                    off, flen, seq = VOIP_SHM_PTR_V2_STRUCT.unpack_from(payload, 0)
                    assert seq == idx + 1
                    raw = read_shm_slot_v2(
                        mm,
                        off,
                        slot_size,
                        expected_seq=seq,
                        width=w,
                        height=h,
                        frame_len=flen,
                        allowed_slots=(0, 1, 2, 3),
                    )
                    assert raw is not None
                    got_burst.append((w, h, raw))
                    write_shm_consumed_seq(mm, ctrl_offset, seq)

                assert got_burst == frames_burst[:4]

                # Now that consumed_seq==4, server resumes and sends frames_after cleanly!
                resume_gate.set()
                got_after: list[tuple[int, int, bytes]] = []
                for expected_seq in (5, 6):
                    msg = await ws.receive(timeout=2.0)
                    kind, w, h, _rot, payload = unpack_voip_frame(msg.data)
                    assert kind == VOIP_KIND_VIDEO_SHM
                    off, flen, seq = VOIP_SHM_PTR_V2_STRUCT.unpack_from(payload, 0)
                    assert seq == expected_seq
                    raw = read_shm_slot_v2(
                        mm,
                        off,
                        slot_size,
                        expected_seq=seq,
                        width=w,
                        height=h,
                        frame_len=flen,
                        allowed_slots=(0, 1, 2, 3),
                    )
                    assert raw is not None
                    got_after.append((w, h, raw))
                    write_shm_consumed_seq(mm, ctrl_offset, seq)

                assert got_after == frames_after
            finally:
                mm.close()
        await voip.hangup(call_id)
    finally:
        await server.stop()


async def test_tg_bridge_backward_compat_with_legacy_v1_wechatd_shm(tmp_path: Path) -> None:
    """New tg-bridge must gracefully fall back to v1 SHM when connecting to an older
    wechatd whose media.ready['shm'] omits version/header_size/ctrl_offset.
    """
    import mmap
    import os

    from aiohttp import WSMsgType, web

    from tg_bridge.calls import (
        VOIP_KIND_VIDEO_SHM,
        VOIP_SHM_PTR_STRUCT,
        BridgedCallSession,
        pack_voip_frame,
        unpack_voip_frame,
    )

    slot_size = (640 * 360 * 3) // 2
    shm_path = tmp_path / "legacy_v1.shm"
    fd = os.open(str(shm_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.ftruncate(fd, slot_size * 4)
        srv_mm = mmap.mmap(fd, slot_size * 4, access=mmap.ACCESS_WRITE)
    finally:
        os.close(fd)

    dl_frame = bytes([0x3A]) * FRAME_BYTES_360P
    ul_frame = bytes([0x7B]) * FRAME_BYTES_360P
    ack_received: list[dict[str, Any]] = []
    ul_received: list[tuple[int, int, int, bytes]] = []
    ul_done = asyncio.Event()

    async def _legacy_ws_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        # Legacy media.ready: NO version / header_size / ctrl_offset fields
        await ws.send_json(
            {
                "type": "media.ready",
                "call_id": "legacy_call",
                "media": "video",
                "video": {"quality": "360p", "width": 640, "height": 360, "fps": 15, "uplink_enabled": True},
                "shm": {
                    "path": str(shm_path),
                    "slot_size": slot_size,
                    "dl_slots": [0, 1],
                    "ul_slots": [2, 3],
                },
            }
        )
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                ctrl = msg.json()
                ack_received.append(ctrl)
                if ctrl.get("type") == "media.shm_ack":
                    # Write legacy v1 downlink frame directly at offset 0 (no seqlock header)
                    srv_mm[0:FRAME_BYTES_360P] = dl_frame
                    ptr = VOIP_SHM_PTR_STRUCT.pack(0, FRAME_BYTES_360P)
                    await ws.send_bytes(pack_voip_frame(VOIP_KIND_VIDEO_SHM, 640, 360, ptr))
            elif msg.type == WSMsgType.BINARY:
                kind, w, h, rot, payload = unpack_voip_frame(msg.data)
                if kind == VOIP_KIND_VIDEO_SHM:
                    assert len(payload) == VOIP_SHM_PTR_STRUCT.size
                    off, flen = VOIP_SHM_PTR_STRUCT.unpack_from(payload, 0)
                    ul_received.append((w, h, rot, bytes(srv_mm[off : off + flen])))
                    ul_done.set()
                    break
        return ws

    app = web.Application()
    app.router.add_get("/v1/calls/{call_id}/media", _legacy_ws_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    store = Store(tmp_path / "legacy.db")
    owner_id = 10001
    store.owner = owner_id
    driver = FakeTgP2PDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{port}", token="tok")
    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", data_dir=tmp_path)
    core = BridgeCore(config=cfg, store=store, wechat=client, bot=FakeBotClient(), call_driver=driver)
    sess = BridgedCallSession(
        call_id="legacy_call",
        thread_id="wxid_alice",
        peer_name="Alice",
        media="video",
        direction="inbound",
        wx_state="connected",
        tg_state="connected",
        virtual_cam_ready=True,
        video_quality="360p",
        video_width=640,
        video_height=360,
        video_fps=15,
        owner_id=owner_id,
    )
    core.calls._session = sess
    pump_task = asyncio.create_task(core.calls._pump_wechat_media_ws(sess, driver))
    try:
        await asyncio.wait_for(driver.video_received_event.wait(), timeout=3.0)
        assert sess.shm_version == 1
        assert ack_received == [{"type": "media.shm_ack"}]
        assert driver.sent_video == [(owner_id, 640, 360, dl_frame)]

        await driver.simulate_owner_camera(owner_id, 640, 360, 90, ul_frame)
        await asyncio.wait_for(ul_done.wait(), timeout=3.0)
        assert ul_received == [(640, 360, 90, ul_frame)]
    finally:
        sess.closing = True
        pump_task.cancel()
        try:
            await pump_task
        except asyncio.CancelledError:
            pass
        await client.close()
        await runner.cleanup()
        srv_mm.close()
        shm_path.unlink(missing_ok=True)
        store.close()


def test_pack_unpack_zero_copy_and_v2_ptr_validation() -> None:
    """Verify tg_bridge.calls.unpack_voip_frame returns a zero-copy memoryview slice,
    pack_voip_frame handles bytes/bytearray/memoryview, and v1/v2 SHM pointers validate cleanly.
    """
    import pytest

    from tg_bridge.calls import (
        VOIP_KIND_AUDIO,
        VOIP_KIND_VIDEO,
        VOIP_KIND_VIDEO_SHM,
        VOIP_SHM_PTR_STRUCT,
        VOIP_SHM_PTR_V2_STRUCT,
        pack_voip_frame,
        unpack_voip_frame,
    )
    from wechat_box.voip import unpack_voip_frame_view

    raw_i420 = bytearray(b"\x5a" * ((320 * 180 * 3) // 2))
    packed_from_ba = pack_voip_frame(VOIP_KIND_VIDEO, 320, 180, raw_i420, rotation=90)
    packed_from_mv = pack_voip_frame(VOIP_KIND_VIDEO, 320, 180, memoryview(raw_i420), rotation=90)
    assert packed_from_ba == packed_from_mv

    kind, w, h, rot, payload_mv = unpack_voip_frame(packed_from_ba)
    assert (kind, w, h, rot) == (VOIP_KIND_VIDEO, 320, 180, 90)
    assert isinstance(payload_mv, memoryview)
    assert payload_mv.obj is packed_from_ba
    assert payload_mv == raw_i420

    # Zero-copy view in wechat_box.voip as well
    kind2, w2, h2, rot2, wx_mv = unpack_voip_frame_view(packed_from_ba)
    assert (kind2, w2, h2, rot2) == (VOIP_KIND_VIDEO, 320, 180, 90)
    assert isinstance(wx_mv, memoryview)
    assert wx_mv.obj is packed_from_ba

    # Both v1 (8B) and v2 (16B) SHM pointers validate; other lengths rejected
    p1 = pack_voip_frame(VOIP_KIND_VIDEO_SHM, 640, 360, VOIP_SHM_PTR_STRUCT.pack(0, FRAME_BYTES_360P))
    p2 = pack_voip_frame(VOIP_KIND_VIDEO_SHM, 640, 360, VOIP_SHM_PTR_V2_STRUCT.pack(0, FRAME_BYTES_360P, 42))
    assert unpack_voip_frame(p1)[4] == VOIP_SHM_PTR_STRUCT.pack(0, FRAME_BYTES_360P)
    assert unpack_voip_frame(p2)[4] == VOIP_SHM_PTR_V2_STRUCT.pack(0, FRAME_BYTES_360P, 42)
    with pytest.raises(ValueError, match="SHM"):
        unpack_voip_frame(pack_voip_frame(VOIP_KIND_VIDEO_SHM, 640, 360, b"\x00" * 12))

    # Unknown kind rejected
    with pytest.raises(ValueError, match="Unknown"):
        unpack_voip_frame(pack_voip_frame(99, 1, 1, b"abc"))

    # Audio roundtrip works seamlessly with memoryview equality
    pcm = b"\x01\x02" * 480
    ak, ar, ac, arot, amv = unpack_voip_frame(pack_voip_frame(VOIP_KIND_AUDIO, 48000, 1, pcm))
    assert (ak, ar, ac, arot, amv) == (VOIP_KIND_AUDIO, 48000, 1, 0, pcm)
    assert isinstance(amv, memoryview)


async def test_shm_v2_downlink_and_uplink_recover_after_media_mismatch_ignores_4_frames(tmp_path: Path) -> None:
    """Reproduce consumer-progress deadlock: if the receiver temporarily has media='voice'
    and ignores 4 v2 SHM pointers, consumed_seq MUST still advance so switching back to
    media='video' immediately resumes both downlink and uplink video without wedging.
    """
    shm_dir = tmp_path / "shm_mismatch"
    shm_dir.mkdir()

    dl_phase1_gate = asyncio.Event()
    dl_phase1_done = asyncio.Event()
    dl_phase2_gate = asyncio.Event()

    dl_ignored = [(640, 360, bytes([0x10 + i]) * FRAME_BYTES_360P) for i in range(4)]
    dl_after = (360, 640, bytes([0x99]) * FRAME_BYTES_360P)

    class _PhasedBackend(FakeVoipMediaBackend):
        async def iter_downlink_video(
            self,
            _bounds_fn: Callable[[], tuple[int, int, int, int]],
        ) -> AsyncIterator[tuple[int, int, bytes]]:
            await dl_phase1_gate.wait()
            for item in dl_ignored:
                yield item
                await asyncio.sleep(0.01)
            dl_phase1_done.set()
            await dl_phase2_gate.wait()
            yield dl_after
            while not self.closed:
                await asyncio.sleep(0.05)

    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=_make_incoming_video_win()))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    backend = _PhasedBackend(downlink_audio=[], downlink_video=[])
    fake_sup = _make_fake_sup(vcam=True)
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: backend,
        video_quality="360p",
        auto_orientation=True,
        shm_dir=shm_dir,
    )
    server = WeChatdServer(
        token="mismatch-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        supervisor=fake_sup,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "bridge.db")
    owner_id = 10001
    store.owner = owner_id
    store.link("wxid_alice", -20001, "Alice")
    driver = FakeTgP2PDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="mismatch-tok")
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        data_dir=tmp_path,
        call_relay_enabled=True,
        voip_video_quality="360p",
        voip_auto_orientation=True,
    )
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=client,
        bot=FakeBotClient(),
        user=FakeMTProtoAccount(owner_id, username="owner", phone="15550001111"),
        relay=FakeMTProtoAccount(20002, username="relay", phone="15550002222"),
        user_authorized=True,
        relay_authorized=True,
        call_driver=driver,
    )
    sse_task = asyncio.create_task(core.run_sse_loop())
    try:
        await voip.poll_once()
        await asyncio.wait_for(driver.connected_event.wait(), timeout=3.0)

        # Wait for SHM v2 to attach AND initial call.updated SSE to settle
        for _ in range(50):
            sess = core.calls.active_session
            if sess is not None and sess.shm_mm is not None and sess.wx_state == "connected":
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        sess = core.calls.active_session
        assert sess is not None and sess.shm_mm is not None and sess.shm_version == 2

        # 1. Downlink mismatch: temporarily flip tg-bridge session to "voice" while 4 pointers arrive
        sess.media = "voice"
        dl_phase1_gate.set()
        await asyncio.wait_for(dl_phase1_done.wait(), timeout=3.0)
        await asyncio.sleep(0.05)
        assert driver.sent_video == []

        # Switch back to "video" and emit frame 5 -> wechatd MUST NOT be deadlocked!
        sess.media = "video"
        dl_phase2_gate.set()
        await asyncio.wait_for(driver.video_received_event.wait(), timeout=1.0)
        assert driver.sent_video[-1] == (owner_id, 360, 640, dl_after[2])

        # 2. Uplink mismatch: temporarily flip wechatd call to "voice" while tg-bridge sends 4 uplink frames
        assert voip.current_call is not None
        voip.current_call.media = "voice"
        for i in range(4):
            sess.last_ul_video_ts = (sess.last_ul_video_ts or time.monotonic()) - 1.0
            await driver.simulate_owner_camera(owner_id, 640, 360, 0, bytes([0xB0 + i]) * FRAME_BYTES_360P)
        await asyncio.sleep(0.05)
        assert backend.uplink_video == []

        # Switch wechatd call back to "video" and send 5th uplink frame -> MUST NOT be deadlocked!
        voip.current_call.media = "video"
        ul_after = bytes([0xEE]) * FRAME_BYTES_360P
        sess.last_ul_video_ts = (sess.last_ul_video_ts or time.monotonic()) - 1.0
        await driver.simulate_owner_camera(owner_id, 360, 640, 90, ul_after)
        await asyncio.wait_for(backend.uplink_video_event.wait(), timeout=1.0)
        assert backend.uplink_video[-1] == (360, 640, 90, ul_after)
    finally:
        dl_phase1_gate.set()
        dl_phase2_gate.set()
        await core.stop()
        sse_task.cancel()
        try:
            await sse_task
        except asyncio.CancelledError:
            pass
        await client.close()
        await server.stop()
        store.close()


async def test_shm_v2_writer_stall_fallback_overwrites_oldest_slot_safely(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """If consumed_seq stops advancing for longer than VOIP_SHM_STALL_RECOVERY_SEC, the
    writer must break out of backpressure by safely overwriting the oldest slot (protected
    by seqlock) instead of stalling indefinitely.
    """
    import mmap
    import os

    import aiohttp

    import wechat_box.voip as voip_mod
    from tg_bridge.calls import VOIP_KIND_VIDEO_SHM, VOIP_SHM_PTR_V2_STRUCT, read_shm_slot_v2
    from wechat_box.voip import unpack_voip_frame

    # Speed up stall recovery threshold for deterministic fast test
    monkeypatch.setattr(voip_mod, "VOIP_SHM_STALL_RECOVERY_SEC", 0.08, raising=False)

    shm_dir = tmp_path / "shm_stall"
    shm_dir.mkdir()
    ack_gate = asyncio.Event()

    frames = [
        (640, 360, bytes([0x21]) * FRAME_BYTES_360P),
        (640, 360, bytes([0x22]) * FRAME_BYTES_360P),
        (640, 360, bytes([0x23]) * FRAME_BYTES_360P),
        (640, 360, bytes([0x24]) * FRAME_BYTES_360P),
        # Frame 5 emitted immediately (dropped under backpressure)
        (640, 360, bytes([0x25]) * FRAME_BYTES_360P),
        # Frame 6 emitted after >0.08s stall (must overwrite slot 0 with seq=5!)
        (360, 640, bytes([0x26]) * FRAME_BYTES_360P),
    ]

    class _StallBackend(FakeVoipMediaBackend):
        async def iter_downlink_video(
            self,
            _bounds_fn: Callable[[], tuple[int, int, int, int]],
        ) -> AsyncIterator[tuple[int, int, bytes]]:
            await ack_gate.wait()
            for item in frames[:5]:
                yield item
                await asyncio.sleep(0)
            await asyncio.sleep(0.12)
            yield frames[5]
            while not self.closed:
                await asyncio.sleep(0.05)

    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=_make_incoming_video_win()))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    backend = _StallBackend(downlink_audio=[], downlink_video=[])
    fake_sup = _make_fake_sup(vcam=True)
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: backend,
        video_quality="360p",
        auto_orientation=True,
        shm_dir=shm_dir,
    )
    server = WeChatdServer(
        token="stall-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        supervisor=fake_sup,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    try:
        await voip.poll_once()
        assert voip.current_call is not None
        call_id = voip.current_call.call_id

        ws_url = f"http://127.0.0.1:{server.bound_port}/v1/calls/{call_id}/media"
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(ws_url, headers={"Authorization": "Bearer stall-tok"}) as ws,
        ):
            ready = await ws.receive_json()
            shm_meta = ready["shm"]
            slot_size = int(shm_meta["slot_size"])
            ctrl_offset = int(shm_meta["ctrl_offset"])
            ctrl_size = int(shm_meta["ctrl_size"])

            fd = os.open(shm_meta["path"], os.O_RDWR)
            try:
                mm = mmap.mmap(fd, ctrl_offset + ctrl_size, access=mmap.ACCESS_WRITE)
            finally:
                os.close(fd)

            try:
                await ws.send_json({"type": "media.shm_ack", "version": 2})
                await asyncio.sleep(0.03)
                ack_gate.set()

                # Never advance consumed_seq! Wait for 5 pointers (4 initial + 1 stall-recovery overwrite)
                ptrs: list[tuple[int, int, int, int, int]] = []
                for _ in range(5):
                    msg = await ws.receive(timeout=1.0)
                    kind, w, h, _rot, payload = unpack_voip_frame(msg.data)
                    assert kind == VOIP_KIND_VIDEO_SHM
                    off, flen, seq = VOIP_SHM_PTR_V2_STRUCT.unpack_from(payload, 0)
                    ptrs.append((off, flen, seq, w, h))

                # Pointer 1 (slot 0, seq=1) was overwritten by pointer 5 (slot 0, seq=5) -> seqlock MUST reject ptr 1!
                off1, flen1, seq1, w1, h1 = ptrs[0]
                assert off1 == 0 and seq1 == 1
                assert (
                    read_shm_slot_v2(
                        mm,
                        off1,
                        slot_size,
                        expected_seq=seq1,
                        width=w1,
                        height=h1,
                        frame_len=flen1,
                        allowed_slots=(0, 1, 2, 3),
                    )
                    is None
                )

                # Pointer 5 (slot 0, seq=5, 360x640, 0x26) MUST read cleanly!
                off5, flen5, seq5, w5, h5 = ptrs[4]
                assert off5 == 0 and seq5 == 5 and (w5, h5) == (360, 640)
                raw5 = read_shm_slot_v2(
                    mm,
                    off5,
                    slot_size,
                    expected_seq=seq5,
                    width=w5,
                    height=h5,
                    frame_len=flen5,
                    allowed_slots=(0, 1, 2, 3),
                )
                assert raw5 == frames[5][2]
            finally:
                mm.close()
        await voip.hangup(call_id)
    finally:
        await server.stop()


async def test_shm_v2_uplink_writer_stall_fallback(tmp_path: Path, monkeypatch: Any) -> None:
    """Symmetrical stall fallback for tg-bridge uplink SHM v2 writer."""
    import mmap
    import os

    import tg_bridge.calls as calls_mod
    from tg_bridge.calls import (
        VOIP_SHM_CTRL_SIZE,
        VOIP_SHM_PTR_V2_STRUCT,
        BridgedCallSession,
        read_shm_slot_v2,
        unpack_voip_frame,
    )
    from wechat_box.voip import VOIP_SHM_SLOT_SIZE

    monkeypatch.setattr(calls_mod, "VOIP_SHM_STALL_RECOVERY_SEC", 0.06, raising=False)

    class _RecordingWs:
        def __init__(self) -> None:
            self.closed = False
            self.sent: list[bytes] = []

        async def send_bytes(self, data: bytes) -> None:
            self.sent.append(data)

    slot_size = VOIP_SHM_SLOT_SIZE
    ctrl_offset = slot_size * 8
    shm_path = tmp_path / "ul_stall.shm"
    fd = os.open(str(shm_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.ftruncate(fd, ctrl_offset + VOIP_SHM_CTRL_SIZE)
        mm = mmap.mmap(fd, ctrl_offset + VOIP_SHM_CTRL_SIZE, access=mmap.ACCESS_WRITE)
    finally:
        os.close(fd)

    store = Store(tmp_path / "ul_stall.db")
    store.owner = 10001
    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", data_dir=tmp_path)
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=WeChatdClient(base_url="http://127.0.0.1:9", token="t"),
        bot=FakeBotClient(),
        call_driver=FakeTgP2PDriver(),
    )
    ws = _RecordingWs()
    sess = BridgedCallSession(
        call_id="ul_stall_call",
        thread_id="wxid_alice",
        peer_name="Alice",
        media="video",
        direction="inbound",
        wx_state="connected",
        tg_state="connected",
        virtual_cam_ready=True,
        video_quality="360p",
        video_width=640,
        video_height=360,
        video_fps=15,
        owner_id=10001,
        media_ws=ws,  # type: ignore[arg-type]
        shm_mm=mm,
        shm_slot_size=slot_size,
        shm_dl_slots=(0, 1, 2, 3),
        shm_ul_slots=(4, 5, 6, 7),
        shm_version=2,
        shm_ctrl_offset=ctrl_offset,
    )
    core.calls._session = sess
    try:
        # Fill all 4 uplink slots without advancing ul_consumed_seq
        for i in range(4):
            sess.last_ul_video_ts = None
            await core.calls._on_tg_video_frame(10001, 640, 360, 0, bytes([0x31 + i]) * FRAME_BYTES_360P)
        assert len(ws.sent) == 4

        # Immediate 5th frame is dropped under backpressure
        sess.last_ul_video_ts = None
        await core.calls._on_tg_video_frame(10001, 640, 360, 0, bytes([0x35]) * FRAME_BYTES_360P)
        assert len(ws.sent) == 4

        # After >0.06s stall, 6th frame overwrites oldest uplink slot (slot 4) safely with seq=5
        await asyncio.sleep(0.09)
        sess.last_ul_video_ts = None
        f_recover = bytes([0x36]) * FRAME_BYTES_360P
        await core.calls._on_tg_video_frame(10001, 360, 640, 90, f_recover)
        assert len(ws.sent) == 5

        kind, w, h, rot, payload = unpack_voip_frame(ws.sent[-1])
        assert (kind, w, h, rot) == (calls_mod.VOIP_KIND_VIDEO_SHM, 360, 640, 90)
        off, flen, seq = VOIP_SHM_PTR_V2_STRUCT.unpack_from(payload, 0)
        assert off == slot_size * 4 and seq == 5
        assert (
            read_shm_slot_v2(
                mm,
                off,
                slot_size,
                expected_seq=5,
                width=360,
                height=640,
                frame_len=flen,
                allowed_slots=(4, 5, 6, 7),
            )
            == f_recover
        )
    finally:
        await core.wechat.close()
        mm.close()
        shm_path.unlink(missing_ok=True)
        store.close()

