"""Mobile-to-mobile video call optimization regression tests (Modules 1-4)."""

from __future__ import annotations

import asyncio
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

from tg_bridge.calls import (
    VOIP_HEADER_SIZE,
    VOIP_KIND_VIDEO_SHM,
    VOIP_SHM_PTR_V2_STRUCT,
    BridgedCallSession,
    CallBridgeManager,
    PyTgCallsP2PDriver,
    unpack_voip_frame,
)
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeConfig, BridgeCore
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode
from wechat_box.server import WeChatdServer
from wechat_box.ui_queue import UIQueue
from wechat_box.voip import VoipManager
from wechat_box.x11_input import JitterConfig

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_incoming_video_dialog(peer_name: str = "Alice", bounds: tuple[int, int, int, int] = (400, 80, 360, 640)) -> AtspiNode:
    children = [
        AtspiNode(role="label", name="邀请你视频通话"),
        AtspiNode(role="push button", name="拒绝", bounds=(430, 580, 60, 60), actions=["click"]),
        AtspiNode(role="push button", name="接受", bounds=(670, 580, 60, 60), actions=["click"]),
        AtspiNode(role="push button", name="挂断", bounds=(550, 580, 60, 60), actions=["click"]),
    ]
    if peer_name:
        children.insert(0, AtspiNode(role="label", name=peer_name))
    return AtspiNode(role="dialog", name="视频通话", bounds=bounds, children=children)


def _make_fake_sup(*, vcam: bool = True, geometry: str = "1280x800") -> Any:
    return SimpleNamespace(
        is_wechat_running=True,
        virtual_mic_ready=True,
        virtual_spk_ready=True,
        virtual_cam_ready=vcam,
        resolved_v4l2_device="/dev/video0" if vcam else "",
        config=SimpleNamespace(display=":1", vnc_geometry=geometry),
    )


# ===========================================================================
# Module 1: High-Res Mobile SHM, 30fps->20/24fps Phase Pacing, 20ms Audio & tmpfs
# ===========================================================================


async def test_uplink_4_3_1080p_and_qhd_stay_on_shm_without_ws_flood(tmp_path: Path) -> None:
    """Mobile 4:3 (1280x960 = 1.84MB), 1080p (1920x1080 = 3.11MB), and QHD (2560x1440 = 5.53MB)
    camera frames must travel strictly via 24-byte SHM pointers and never flood or crash media_ws.
    """
    shm_dir = tmp_path / "shm_hires"
    shm_dir.mkdir()

    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=_make_incoming_video_dialog()))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    backend = FakeVoipMediaBackend(downlink_audio=[], downlink_video=[])
    fake_sup = _make_fake_sup(vcam=True)
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: backend,
        video_quality="720p",
        auto_orientation=True,
        shm_dir=shm_dir,
    )
    server = WeChatdServer(
        token="hires-shm-tok",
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
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="hires-shm-tok")
    core = BridgeCore(
        config=BridgeConfig(
            tg_api_id=12345,
            tg_api_hash="hash",
            tg_bot_token="123:ABC",
            data_dir=tmp_path,
            call_relay_enabled=True,
            voip_video_quality="720p",
        ),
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
    sent_ws_frames: list[bytes] = []

    try:
        await voip.poll_once()
        await asyncio.wait_for(driver.connected_event.wait(), timeout=3.0)

        sess: BridgedCallSession | None = None
        for _ in range(60):
            sess = core.calls.active_session
            if sess is not None and sess.shm_mm is not None and sess.media_ws is not None:
                break
            await asyncio.sleep(0.02)
        assert sess is not None and sess.shm_mm is not None and sess.media_ws is not None

        orig_send_bytes = sess.media_ws.send_bytes

        async def _spy_send_bytes(data: bytes, *args: Any, **kwargs: Any) -> None:
            sent_ws_frames.append(bytes(data))
            await orig_send_bytes(data, *args, **kwargs)

        sess.media_ws.send_bytes = _spy_send_bytes  # type: ignore[method-assign]

        # 1. iPhone/Android 4:3 sensor frame: 1280x960 @ rotation=90 (1,843,200 B > old 1,382,400 B)
        frame_4_3 = b"\x43" * ((1280 * 960 * 3) // 2)
        sess.last_ul_video_ts = None
        await driver.simulate_owner_camera(owner_id, 1280, 960, 90, frame_4_3)

        # 2. 1080p mobile camera frame: 1920x1080 @ rotation=270 (3,110,400 B)
        frame_1080p = b"\x68" * ((1920 * 1080 * 3) // 2)
        sess.last_ul_video_ts = None
        await driver.simulate_owner_camera(owner_id, 1920, 1080, 270, frame_1080p)

        # 3. Oversized QHD 2560x1440 frame (5,529,600 B > 4 MiB WS max_msg_size!)
        frame_qhd = b"\x7a" * ((2560 * 1440 * 3) // 2)
        sess.last_ul_video_ts = None
        await driver.simulate_owner_camera(owner_id, 2560, 1440, 90, frame_qhd)

        for _ in range(60):
            if len(backend.uplink_video) >= 3:
                break
            await asyncio.sleep(0.02)

        assert len(backend.uplink_video) == 3
        # Every single WS video packet MUST be a compact 24-byte SHM v2 pointer (zero inline MB bursts!)
        assert len(sent_ws_frames) == 3
        for raw_pkt in sent_ws_frames:
            assert len(raw_pkt) == VOIP_HEADER_SIZE + VOIP_SHM_PTR_V2_STRUCT.size == 24
            kind, _w, _h, _rot, _pl = unpack_voip_frame(raw_pkt)
            assert kind == VOIP_KIND_VIDEO_SHM

        assert backend.uplink_video[0] == (1280, 960, 90, frame_4_3)
        assert backend.uplink_video[1] == (1920, 1080, 270, frame_1080p)
        qhd_w, qhd_h, qhd_rot, qhd_bytes = backend.uplink_video[2]
        assert (qhd_w, qhd_h, qhd_rot) == (1280, 720, 90)
        assert len(qhd_bytes) == (1280 * 720 * 3) // 2
    finally:
        await core.stop()
        sse_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sse_task
        await client.close()
        await server.stop()
        store.close()


@pytest.mark.parametrize(
    ("quality", "target_fps", "expected_min", "expected_max"),
    [
        ("240p", 12, 11, 13),
        ("360p", 15, 14, 16),
        ("480p", 20, 19, 21),
        ("720p", 24, 23, 25),
    ],
)
async def test_uplink_30fps_mobile_source_paces_accurately_to_20_and_24fps(
    monkeypatch: pytest.MonkeyPatch,
    quality: str,
    target_fps: int,
    expected_min: int,
    expected_max: int,
) -> None:
    """A 30fps (33.33ms) mobile camera must achieve ~20fps on 480p and ~24fps on 720p,
    never collapsing to 15fps due to naive interval resets, nor bursting after a stall.
    """
    fake_now = 100.0
    monkeypatch.setattr("tg_bridge.calls.time.monotonic", lambda: fake_now)

    sent_packets: list[bytes] = []

    class _DummyWS:
        closed = False

        async def send_bytes(self, data: bytes) -> None:
            sent_packets.append(data)

    fake_core = SimpleNamespace(
        store=SimpleNamespace(owner=10001),
        relay=None,
        relay_ready=False,
    )
    mgr = CallBridgeManager(fake_core, video_quality=quality)  # type: ignore[arg-type]
    sess = BridgedCallSession(
        call_id="wxcall_fps",
        thread_id="wxid_alice",
        peer_name="Alice",
        media="video",
        direction="inbound",
        wx_state="connected",
        tg_state="connected",
        virtual_cam_ready=True,
        video_quality=quality,
        video_width=360,
        video_height=640,
        video_fps=target_fps,
        owner_id=10001,
        media_ws=_DummyWS(),  # type: ignore[arg-type]
    )
    mgr._session = sess

    frame = b"\x80" * ((160 * 120 * 3) // 2)
    # 30 frames over 1.0 second at 30.0 fps (dt = 1/30 s)
    for idx in range(30):
        fake_now = 100.0 + (idx / 30.0)
        await mgr._on_tg_video_frame(10001, 160, 120, 90, frame)

    assert expected_min <= len(sent_packets) <= expected_max, (
        f"Expected {expected_min}..{expected_max} frames/sec for {quality} ({target_fps}fps) from 30fps camera, "
        f"got {len(sent_packets)}"
    )

    # Simulate 2.0s camera pause followed by rapid 5ms jitter double-arrival: must NOT burst catch-up frames!
    before_stall = len(sent_packets)
    fake_now = 103.0
    await mgr._on_tg_video_frame(10001, 160, 120, 90, frame)
    fake_now = 103.005
    await mgr._on_tg_video_frame(10001, 160, 120, 90, frame)
    assert len(sent_packets) - before_stall == 1


async def test_uplink_20ms_audio_coalesced_into_single_packet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Native 20ms (1920 B) Opus frames from PyTgCalls must be forwarded as a single 1920 B chunk
    rather than split into two 960 B callbacks, while 10ms (960 B) frames still forward immediately.
    """
    handlers: dict[str, Callable[..., Any]] = {}

    class _FakePyTgCalls:
        def __init__(self, _client: Any) -> None:
            pass

        def on_update(self, flt: Any = None) -> Callable[[Any], Any]:
            def _decorator(fn: Any) -> Any:
                handlers[str(flt)] = fn
                return fn

            return _decorator

        async def start(self) -> None:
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
        stream_frame=lambda direction, device: f"stream:{direction}:{device}",
        chat_update=lambda status: f"chat:{status}",
    )
    fake_exc = py_types.ModuleType("pytgcalls.exceptions")
    fake_exc.NotInCallError = type("NotInCallError", (Exception,), {})  # type: ignore[attr-defined]
    fake_types = py_types.ModuleType("pytgcalls.types")
    fake_types.ChatUpdate = SimpleNamespace(Status=SimpleNamespace(LEFT_CALL="left", INCOMING_CALL="in"))  # type: ignore[attr-defined]
    fake_types.Device = SimpleNamespace(MICROPHONE="mic", CAMERA="cam")  # type: ignore[attr-defined]
    fake_types.Direction = SimpleNamespace(INCOMING="in")  # type: ignore[attr-defined]
    fake_types.Frame = SimpleNamespace(Info=lambda **kw: kw)  # type: ignore[attr-defined]
    fake_types.StreamFrames = object  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "ntgcalls", fake_ntg)
    monkeypatch.setitem(sys.modules, "pytgcalls", fake_pytg)
    monkeypatch.setitem(sys.modules, "pytgcalls.exceptions", fake_exc)
    monkeypatch.setitem(sys.modules, "pytgcalls.types", fake_types)

    received: list[bytes] = []

    async def _on_audio(_uid: int, pcm: bytes) -> None:
        received.append(pcm)

    async def _noop(*_a: Any) -> None:
        pass

    drv = PyTgCallsP2PDriver(relay_client=object())
    drv.bind_callbacks(
        on_audio_frame=_on_audio,
        on_video_frame=_noop,
        on_remote_hangup=_noop,
        on_incoming_call=_noop,
    )
    await drv.ensure_started()
    mic_cb = handlers["stream:in:mic"]

    # 1. Single 20ms (1920 B) frame -> 1 callback of 1920 B (NOT 2 x 960 B!)
    pkt_20ms = b"\x21" * 1920
    await mic_cb(None, SimpleNamespace(chat_id=10001, frames=[SimpleNamespace(frame=pkt_20ms)]))
    assert received == [pkt_20ms]

    # 2. 40ms (3840 B) burst -> 2 callbacks of 1920 B
    received.clear()
    pkt_40ms = (b"\x31" * 1920) + (b"\x32" * 1920)
    await mic_cb(None, SimpleNamespace(chat_id=10001, frames=[SimpleNamespace(frame=pkt_40ms)]))
    assert received == [b"\x31" * 1920, b"\x32" * 1920]

    # 3. Single 10ms (960 B) frame -> immediate 1 callback of 960 B (zero added buffering lag)
    received.clear()
    pkt_10ms = b"\x11" * 960
    await mic_cb(None, SimpleNamespace(chat_id=10001, frames=[SimpleNamespace(frame=pkt_10ms)]))
    assert received == [pkt_10ms]


def test_shm_dir_prefers_shared_tmpfs_and_compose_mounts_ram_tmpfs(tmp_path: Path) -> None:
    """VoIP SHM directory resolution must prefer /run/wxbridge/shm tmpfs when present
    (falling back to sock_path.parent), and compose.yaml must declare a RAM tmpfs volume for it.
    """
    from wechat_box.voip import resolve_voip_shm_dir

    run_dir = tmp_path / "wxbridge"
    run_dir.mkdir()
    sock = run_dir / "wechatd.sock"

    # Fallback when shm/ subdir is not mounted
    assert resolve_voip_shm_dir(sock) == run_dir

    # Prefers shm/ tmpfs mount when present
    shm_sub = run_dir / "shm"
    shm_sub.mkdir()
    assert resolve_voip_shm_dir(sock) == shm_sub
    assert resolve_voip_shm_dir(None) is None

    compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "wxbridge_shm:/run/wxbridge/shm" in compose_text
    assert compose_text.count("wxbridge_shm:/run/wxbridge/shm") == 2
    assert "type: tmpfs" in compose_text


# ===========================================================================
# Module 2: Direct V4L2 Kernel Writer (Zero _writer_proc) & Wallclock Fallback
# ===========================================================================


async def test_vcam_feeder_direct_v4l2_char_device_eliminates_writer_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When /dev/video0 is a real V4L2 character device supporting VIDIOC_S_FMT(YU12) + write(),
    VirtualCamFeeder must write placeholder and scaled mobile frames directly to the V4L2 fd
    with ZERO _writer_proc ffmpeg subprocess spawned, and close the fd cleanly on stop().
    """
    import shutil
    import stat
    import struct

    from test_voip_vcam import _FakeSubprocess

    from wechat_box.voip import (
        V4L2_BUF_TYPE_VIDEO_OUTPUT,
        V4L2_PIX_FMT_YUV420,
        VIDIOC_S_FMT_LP64,
        VirtualCamFeeder,
        open_v4l2_direct_writer,
    )

    out_w, out_h = 360, 640
    out_bytes = (out_w * out_h * 3) // 2

    ioctl_calls: list[tuple[int, int, bytes]] = []
    written_fds: list[tuple[int, bytes]] = []
    closed_fds: list[int] = []

    def _fake_open(path: str, _flags: int) -> int:
        assert path == "/dev/video0"
        return 77

    def _fake_fstat(fd: int) -> Any:
        assert fd == 77
        return SimpleNamespace(st_mode=stat.S_IFCHR | 0o660)

    def _fake_ioctl(fd: int, req: int, buf: bytearray, mutate: bool = True) -> int:
        assert fd == 77
        assert mutate is True
        ioctl_calls.append((fd, req, bytes(buf)))
        return 0

    def _fake_write(fd: int, data: bytes) -> int:
        written_fds.append((fd, bytes(data)))
        return len(data)

    def _fake_close(fd: int) -> None:
        closed_fds.append(fd)

    # Verify ABI layout of VIDIOC_S_FMT_LP64 request & struct v4l2_format (208 B)
    fd = open_v4l2_direct_writer(
        "/dev/video0",
        out_w,
        out_h,
        open_fn=_fake_open,
        fstat_fn=_fake_fstat,
        ioctl_fn=_fake_ioctl,
        close_fn=_fake_close,
    )
    assert fd == 77
    assert len(ioctl_calls) == 1
    _, req_code, fmt_snap = ioctl_calls[0]
    assert req_code == VIDIOC_S_FMT_LP64 == 0xC0D05605
    assert len(fmt_snap) == 208
    (buf_type,) = struct.unpack_from("<I", fmt_snap, 0)
    w_set, h_set, pixfmt, field_val, stride, sizeimage = struct.unpack_from("<IIIIII", fmt_snap, 8)
    assert buf_type == V4L2_BUF_TYPE_VIDEO_OUTPUT == 2
    assert (w_set, h_set, pixfmt, field_val, stride, sizeimage) == (
        360,
        640,
        V4L2_PIX_FMT_YUV420,
        1,
        360,
        out_bytes,
    )

    # Rejects if driver altered pixelformat or dimensions
    def _altering_ioctl(_fd: int, _req: int, buf: bytearray, _mutate: bool = True) -> int:
        struct.pack_into("<I", buf, 16, 0x56595559)  # YUYV instead of YU12
        return 0

    assert (
        open_v4l2_direct_writer(
            "/dev/video0",
            out_w,
            out_h,
            open_fn=_fake_open,
            fstat_fn=_fake_fstat,
            ioctl_fn=_altering_ioctl,
            close_fn=_fake_close,
        )
        is None
    )
    assert 77 in closed_fds
    closed_fds.clear()
    ioctl_calls.clear()

    # End-to-end VirtualCamFeeder with rotated mobile input: spawns ONLY scaler ffmpeg, ZERO v4l2 writer ffmpeg!
    spawned: list[_FakeSubprocess] = []

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubprocess:
        proc = _FakeSubprocess(list(cmd), scaler_out_bytes=out_bytes, scaler_fill_byte=0x5C)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    feeder = VirtualCamFeeder(
        device="/dev/video0",
        width=out_w,
        height=out_h,
        fps=15,
        direct_v4l2_opener=lambda: open_v4l2_direct_writer(
            "/dev/video0",
            out_w,
            out_h,
            open_fn=_fake_open,
            fstat_fn=_fake_fstat,
            ioctl_fn=_fake_ioctl,
            close_fn=_fake_close,
        ),
        direct_v4l2_writer=_fake_write,
        direct_v4l2_closer=_fake_close,
    )
    await feeder.start()
    try:
        for _ in range(30):
            if written_fds:
                break
            await asyncio.sleep(0.01)
        # Placeholder written directly to fd 77 with ZERO ffmpeg processes spawned!
        assert len(written_fds) >= 1
        assert spawned == []

        # Rotated mobile camera frame (640x360 @ 90 deg) -> spawns ONLY 1 scaler process, still ZERO v4l2 writer proc!
        await feeder.push_frame(640, 360, 90, b"\x33" * ((640 * 360 * 3) // 2))
        scaled_expected = bytes([0x5C]) * out_bytes
        for _ in range(40):
            if any(frame == scaled_expected for _fd, frame in written_fds):
                break
            await asyncio.sleep(0.01)
        assert any(frame == scaled_expected for _fd, frame in written_fds)
        assert len(spawned) == 1
        assert spawned[0].is_scaler
        assert not spawned[0].is_v4l2_writer
        assert "-sws_flags" in spawned[0].cmd
    finally:
        await feeder.stop()

    assert 77 in closed_fds


async def test_vcam_feeder_direct_write_failure_falls_back_to_wallclock_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a V4L2 driver rejects write() (e.g. MMAP-only driver raising EINVAL/EIO),
    VirtualCamFeeder must close the fd and seamlessly fall back to FFmpeg with
    -use_wallclock_as_timestamps 1 so PTS never drifts across 4fps placeholder periods.
    """
    import shutil

    from test_voip_vcam import _FakeSubprocess

    from wechat_box.voip import VirtualCamFeeder

    spawned: list[_FakeSubprocess] = []
    closed_fds: list[int] = []

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubprocess:
        proc = _FakeSubprocess(list(cmd))
        spawned.append(proc)
        return proc

    def _failing_write(_fd: int, _data: bytes) -> int:
        raise OSError(22, "Invalid argument (MMAP required)")

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    feeder = VirtualCamFeeder(
        device="/dev/video0",
        width=240,
        height=426,
        fps=12,
        direct_v4l2_opener=lambda: 88,
        direct_v4l2_writer=_failing_write,
        direct_v4l2_closer=lambda fd: closed_fds.append(fd),
    )
    await feeder.start()
    try:
        for _ in range(40):
            if spawned and spawned[0].stdin.chunks:
                break
            await asyncio.sleep(0.01)
        assert 88 in closed_fds
        assert len(spawned) == 1
        assert spawned[0].is_v4l2_writer
        assert "-use_wallclock_as_timestamps" in spawned[0].cmd
        idx = spawned[0].cmd.index("-use_wallclock_as_timestamps")
        assert spawned[0].cmd[idx + 1] == "1"
    finally:
        await feeder.stop()


# ===========================================================================
# Module 3: Window Geometry, Anti-Desktop-Leak, Cursor Parking, Clean Crop & Rotation
# ===========================================================================


def test_effective_vnc_geometry_expands_for_480p_720p_portrait_and_openbox_rules() -> None:
    """Default 1280x800 geometry must stay 1280x800 on 240p/360p, auto-expand height on
    480p (>=854) and 720p (>=1280) portrait so 9:16 mobile calls are never capped at 800px,
    and respect custom user geometry overrides. Openbox rc.xml must exempt 语音聊天/来电.
    """
    import xml.etree.ElementTree as ET

    from wechat_box.voip import resolve_effective_vnc_geometry

    assert resolve_effective_vnc_geometry("1280x800", "240p", auto_orientation=True) == "1280x800"
    assert resolve_effective_vnc_geometry("1280x800", "360p", auto_orientation=True) == "1280x800"

    g480 = resolve_effective_vnc_geometry("1280x800", "480p", auto_orientation=True)
    w480, h480 = (int(x) for x in g480.split("x"))
    assert w480 == 1280 and h480 >= 896

    g720 = resolve_effective_vnc_geometry("1280x800", "720p", auto_orientation=True)
    w720, h720 = (int(x) for x in g720.split("x"))
    assert w720 == 1280 and h720 >= 1280

    # Landscape-only or explicit custom geometry stays untouched
    assert resolve_effective_vnc_geometry("1280x800", "720p", auto_orientation=False) == "1280x800"
    assert resolve_effective_vnc_geometry("1600x900", "720p", auto_orientation=True) == "1600x900"

    rc_text = (REPO_ROOT / "docker" / "openbox" / "rc.xml").read_text(encoding="utf-8")
    ET.fromstring(rc_text)
    assert "*语音聊天*" in rc_text
    assert "*来电*" in rc_text


async def test_ringing_banner_does_not_poison_video_params_and_outbound_pending_never_grabs_desktop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1) A compact horizontal incoming-call toast (e.g. 360x160) during ringing_in must NOT
    poison call.offered video_width/height into tiny landscape 284x160; it must advertise
    the portrait target (360x640 for 360p).
    2) When outbound dial_voip_call returns before the VoIP window maps (idle), downlink video
    must emit clean studio-black placeholders and NEVER launch x11grab on (0, 0, 1280, 800) chat desktop!
    """
    import shutil

    from test_voip_vcam import _FakeSubprocess

    from wechat_box.voip import LinuxVoipMediaBackend, VoipCall, make_i420_placeholder, resolve_voip_video_profile

    # Part 1: Compact horizontal incoming call banner (360x160) while ringing_in
    banner_call = VoipCall(
        call_id="wxcall_banner",
        thread_id="wxid_alice",
        peer_name="Alice",
        media="video",
        direction="inbound",
        state="ringing_in",
        window_bounds=(880, 40, 360, 160),
    )
    d_ring = banner_call.to_dict(
        video_profile=resolve_voip_video_profile("360p"),
        auto_orientation=True,
        screen_size=(1280, 800),
    )
    assert (d_ring["video_width"], d_ring["video_height"]) == (360, 640)
    assert d_ring["video_orientation"] == "portrait"

    # Part 2: Unmapped outbound call (window_bounds == (0, 0, 0, 0)) must NOT spawn x11grab on root 1280x800!
    spawned_cmds: list[list[str]] = []
    bounds_box: list[tuple[int, int, int, int]] = [(0, 0, 0, 0)]
    real_voip_frame = b"\x44" * ((360 * 640 * 3) // 2)

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubprocess:
        spawned_cmds.append(list(cmd))
        return _FakeSubprocess(list(cmd), downlink_frames=[real_voip_frame])

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    backend = LinuxVoipMediaBackend(
        screen_geometry="1280x800",
        video_quality="360p",
        auto_orientation=True,
    )
    expected_placeholder = make_i420_placeholder(360, 640)
    got: list[tuple[int, int, bytes]] = []
    try:
        async for w, h, frame in backend.iter_downlink_video(lambda: bounds_box[0]):
            got.append((w, h, frame))
            if len(got) == 1:
                # Frame 1 arrived while window is still unmapped: MUST be placeholder, ZERO x11grab spawned!
                assert (w, h) == (360, 640)
                assert frame == expected_placeholder
                assert spawned_cmds == []
                # Now simulate the standalone portrait VoIP window mapping at (460, 80, 360, 640)
                bounds_box[0] = (460, 80, 360, 640)
            else:
                break
    finally:
        await backend.close()

    assert len(got) == 2
    assert got[1] == (360, 640, real_voip_frame)
    assert len(spawned_cmds) == 1
    assert "360x640" in spawned_cmds[0]
    assert "1280x800" not in spawned_cmds[0]


async def test_voip_cursor_parking_csd_topbar_crop_downlink_auto_fit_and_unmaximize() -> None:
    """1) Dialing and answering a VoIP call parks the X11 cursor outside the VoIP window so Qt auto-hides HUD.
    2) inspect_voip_window crops top CSD window-control bar (最小化/最大化/关闭) out of content_bounds.
    3) _build_downlink_video_vf(fit='auto') crops thin same-orientation margins instead of baking black bars.
    4) Connected video call unmaximizes/resizes an accidentally 1280x800-maximized VoIP window via X11 helper.
    """
    from wechat_box.atspi_tree import inspect_voip_window
    from wechat_box.voip import VoipManager, _build_downlink_video_vf

    # 1. CSD top bar crop in inspect_voip_window
    voip_with_csd = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(440, 60, 380, 672),
        children=[
            AtspiNode(role="push button", name="最小化", bounds=(720, 64, 28, 28)),
            AtspiNode(role="push button", name="关闭", bounds=(784, 64, 28, 28)),
            AtspiNode(role="label", name="Alice", bounds=(500, 120, 120, 28)),
            AtspiNode(role="label", name="00:12", bounds=(540, 580, 80, 24)),
            AtspiNode(role="push button", name="挂断", bounds=(598, 620, 64, 64), actions=["click"]),
            AtspiNode(role="push button", name="摄像头", bounds=(490, 620, 64, 64), actions=["click"]),
        ],
    )
    snap = inspect_voip_window(AtspiNode(role="application", name="wechat", children=[voip_with_csd]))
    assert snap.window_bounds == (440, 60, 380, 672)
    # Top 32px CSD bar (60..92) cropped cleanly; height 640 is even!
    assert snap.content_bounds == (440, 92, 380, 640)

    # 2. Downlink auto fit: same orientation (380x640 -> 360x640) crops thin side margin, zero black pad!
    vf_auto_same = _build_downlink_video_vf(380, 640, 360, 640, fit="auto")
    assert "force_original_aspect_ratio=increase" in vf_auto_same and "crop=360:640" in vf_auto_same
    assert "pad=" not in vf_auto_same
    # Orientation mismatch (640x480 -> 360x640) pads to keep full picture
    vf_auto_diff = _build_downlink_video_vf(640, 480, 360, 640, fit="auto")
    assert "force_original_aspect_ratio=decrease" in vf_auto_diff and "pad=360:640:" in vf_auto_diff

    # 3. Cursor parking on dial & answer + X11 window unmaximize/portrait-resize when maximized to 1280x800
    class _TrackingX11(FakeX11):
        def __init__(self) -> None:
            super().__init__()
            self.mouse_moves: list[tuple[int, int]] = []
            self.configured_windows: list[tuple[tuple[int, int, int, int], int, int]] = []

        async def move_mouse(self, x: int, y: int) -> None:
            self.mouse_moves.append((x, y))

        async def configure_voip_window(
            self,
            bounds: tuple[int, int, int, int],
            target_width: int,
            target_height: int,
        ) -> tuple[int, int, int, int] | None:
            self.configured_windows.append((bounds, target_width, target_height))
            nx = (1280 - target_width) // 2
            ny = (800 - target_height) // 2
            return (nx, ny, target_width, target_height)

    watcher = FakeWatcher()
    # Simulate Openbox accidentally maximizing the connected VoIP window to (0, 0, 1280, 800)!
    max_voip_win = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="接受", bounds=(700, 680, 64, 64), actions=["click"]),
            AtspiNode(role="push button", name="挂断", bounds=(520, 680, 64, 64), actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=max_voip_win))
    tx11 = _TrackingX11()
    ui = UIQueue(atspi=atspi, x11=tx11, watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    fake_sup = _make_fake_sup(vcam=False, geometry="1280x800")
    voip = VoipManager(atspi=atspi, ui_queue=ui, watcher=watcher, supervisor=fake_sup, video_quality="360p")

    await voip.poll_once()
    await voip.answer()
    # Cursor must be parked safely outside the centered VoIP window (x <= 16, y >= 36)
    assert len(tx11.mouse_moves) >= 1
    px, py = tx11.mouse_moves[-1]
    assert px <= 16 and py >= 36

    # Connected poll detects maximized 1280x800 VoIP window and resizes it to portrait 360x640!
    connected_max_win = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="00:02"),
            AtspiNode(role="push button", name="挂断", bounds=(600, 680, 64, 64), actions=["click"]),
            AtspiNode(role="push button", name="摄像头", bounds=(480, 680, 64, 64), actions=["click"]),
        ],
    )
    atspi.root = _make_main_and_voip_tree("Alice", voip_window=connected_max_win)
    await voip.poll_once()
    assert len(tx11.configured_windows) == 1
    _, tw, th = tx11.configured_windows[0]
    assert tw == 360 and th >= 640
    assert voip.current_call is not None
    assert voip.current_call.window_bounds[2] == 360


async def test_midcall_mobile_rotation_letterbox_auto_crops_and_restores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a remote WeChat mobile peer rotates their phone sideways mid-call, desktop WeChat keeps
    its X11 window portrait (360x640) and letterboxes the 16:9 stream in the center with dark bars.
    iter_downlink_video must detect the symmetric letterbox, switch output to clean 16:9 landscape,
    and switch back to 9:16 portrait when the peer rotates upright — without restarting ffmpeg!
    """
    import shutil

    from test_voip_vcam import _FakeSubprocess

    from wechat_box.voip import LinuxVoipMediaBackend, detect_i420_letterbox_crop

    w, h = 360, 640

    def _make_portrait_live_frame(luma_top: int = 90, luma_mid: int = 150, luma_bot: int = 70) -> bytes:
        top_rows = h // 3
        mid_rows = h // 3
        bot_rows = h - top_rows - mid_rows
        y_plane = (
            (bytes([luma_top]) * (w * top_rows))
            + (bytes([luma_mid]) * (w * mid_rows))
            + (bytes([luma_bot]) * (w * bot_rows))
        )
        uv_plane = b"\x80" * ((w * h) // 2)
        return y_plane + uv_plane

    def _make_letterboxed_landscape_in_portrait() -> bytes:
        # 360x202 active 16:9 landscape video centered inside 360x640 portrait window (218px dark bars top & bottom)
        bar = 218
        act_h = h - 2 * bar  # 204 (even)
        y_top = bytes([18]) * (w * bar)
        # Active content has real contrast across rows (luma 60..190)
        y_mid = (bytes([75]) * (w * (act_h // 2))) + (bytes([185]) * (w * (act_h - act_h // 2)))
        y_bot = bytes([18]) * (w * bar)
        uv_plane = b"\x80" * ((w * h) // 2)
        return y_top + y_mid + y_bot + uv_plane

    portrait_frame = _make_portrait_live_frame()
    letterbox_frame = _make_letterboxed_landscape_in_portrait()
    all_black_frame = (bytes([16]) * (w * h)) + (b"\x80" * ((w * h) // 2))

    # Unit checks: zero false positives on normal portrait or all-black camera-off frames
    assert detect_i420_letterbox_crop(portrait_frame, w, h) is None
    assert detect_i420_letterbox_crop(all_black_frame, w, h) is None
    crop_box = detect_i420_letterbox_crop(letterbox_frame, w, h)
    assert crop_box == (0, 218, 360, 204)

    # Stream check: 5 portrait frames -> 12 letterboxed landscape frames -> 12 portrait frames
    stream_in = ([portrait_frame] * 5) + ([letterbox_frame] * 12) + ([portrait_frame] * 12)
    spawned: list[_FakeSubprocess] = []

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubprocess:
        proc = _FakeSubprocess(list(cmd), downlink_frames=stream_in)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    backend = LinuxVoipMediaBackend(
        screen_geometry="1280x800",
        video_quality="360p",
        auto_orientation=True,
        letterbox_check_every=5,
    )
    emitted_dims: list[tuple[int, int]] = []
    try:
        async for out_w, out_h, payload in backend.iter_downlink_video(lambda: (440, 80, 360, 640)):
            assert len(payload) == (out_w * out_h * 3) // 2
            emitted_dims.append((out_w, out_h))
            if len(emitted_dims) >= len(stream_in):
                break
    finally:
        await backend.close()

    # Started portrait (360, 640) -> switched to landscape (w > h, 360x204) -> restored back to portrait (360, 640)!
    assert emitted_dims[0] == (360, 640)
    assert any(ew > eh for ew, eh in emitted_dims[12:17]), f"Did not switch to landscape: {emitted_dims}"
    assert emitted_dims[-1] == (360, 640), f"Did not restore portrait after rotating back: {emitted_dims}"
    # Zero ffmpeg restarts needed!
    assert len(spawned) == 1


# ===========================================================================
# Module 4: Fast Hangup Re-Poll, Caller-ID Recovery, Parallel Init & Voice Downgrade
# ===========================================================================


async def test_fast_remote_hangup_repoll_and_placeholder_caller_id_recovery() -> None:
    """1) Steady-state connected poll interval stays >= 1.2s, but the instant idle_misses > 0
    (remote peer hung up), _next_poll_interval drops to <= 0.2s so teardown finishes in < 0.6s.
    2) If an incoming dialog initially renders before peer_name text populates ('微信好友'),
    the next poll MUST overwrite '微信好友' with the real contact remark ('张三'), resolve
    thread_id ('wxid_bob'), and emit call.updated.
    """
    watcher = FakeWatcher()
    # Frame 1: incoming call dialog mapped before Qt populated the caller's name label
    nameless_dialog = _make_incoming_video_dialog(peer_name="")
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=nameless_dialog))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    voip = VoipManager(atspi=atspi, ui_queue=ui, watcher=watcher, poll_interval=0.4)

    await voip.poll_once()
    assert voip.current_call is not None
    assert voip.current_call.peer_name == "微信好友"
    assert voip.current_call.thread_id == ""

    # Frame 2: Qt populates caller name "张三" -> must replace "微信好友", resolve "wxid_bob", and emit call.updated!
    named_dialog = _make_incoming_video_dialog(peer_name="张三")
    atspi.root = _make_main_and_voip_tree("Alice", voip_window=named_dialog)
    await voip.poll_once()
    assert voip.current_call.peer_name == "张三"
    assert voip.current_call.thread_id == "wxid_bob"
    updated_evs = [e for e in watcher.get_events_after(0) if e["type"] == "call.updated"]
    assert len(updated_evs) >= 1
    assert updated_evs[-1]["data"]["peer_name"] == "张三"
    assert updated_evs[-1]["data"]["thread_id"] == "wxid_bob"

    # Frame 3: Call connects -> steady-state poll interval is >= 1.2s
    connected_win = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(400, 80, 360, 640),
        children=[
            AtspiNode(role="label", name="张三"),
            AtspiNode(role="label", name="00:08"),
            AtspiNode(role="push button", name="挂断", actions=["click"]),
        ],
    )
    atspi.root = _make_main_and_voip_tree("Alice", voip_window=connected_win)
    await voip.poll_once()
    assert voip.current_call.state == "connected"
    assert voip._next_poll_interval() >= 1.2

    # Frame 4: Remote peer hangs up -> VoIP window disappears (idle_misses == 1) -> fast re-poll <= 0.2s!
    atspi.root = _make_main_and_voip_tree("Alice", voip_window=None)
    await voip.poll_once()
    assert voip.current_call is not None
    assert voip.current_call.idle_misses == 1
    assert voip._next_poll_interval() <= 0.2


async def test_parallel_cold_start_ringing_and_midcall_video_to_voice_and_camera_toggle(tmp_path: Path) -> None:
    """1) Cold-start inbound call runs sync_mutual_call_contacts and drv.ensure_started concurrently.
    2) Video call card renders [📷 关闭画面] and [📞 切到语音]; toggling camera suppresses uplink frames
    without dropping video, and switching to voice clicks WeChat's '切到语音' button (never '摄像头')
    and reconfigures the Telegram P2P driver down to voice-only (stopping mobile camera drain).
    """
    import time

    from tg_bridge.calls import CALL_CALLBACK_PREFIX

    watcher = FakeWatcher()
    connected_video_win = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(400, 80, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="接受", bounds=(670, 580, 60, 60), actions=["click"]),
            AtspiNode(role="push button", name="挂断", bounds=(550, 580, 60, 60), actions=["click"]),
            AtspiNode(role="push button", name="关闭摄像头", bounds=(430, 500, 60, 60), actions=["click"]),
            AtspiNode(role="push button", name="切到语音", bounds=(670, 500, 60, 60), actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=connected_video_win))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    backend = FakeVoipMediaBackend(downlink_audio=[], downlink_video=[])
    fake_sup = _make_fake_sup(vcam=True)
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: backend,
        video_quality="360p",
    )
    server = WeChatdServer(
        token="m4-tok",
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

    class _SlowParallelDriver(FakeTgP2PDriver):
        def __init__(self) -> None:
            super().__init__(connect_outcome="connected")
            self.downgraded_users: list[int] = []
            self.ensure_started_called = False

        async def ensure_started(self) -> None:
            await asyncio.sleep(0.18)
            self.ensure_started_called = True

        async def downgrade_to_voice(self, user_id: int) -> None:
            self.downgraded_users.append(int(user_id))

    class _SlowOwnerAccount(FakeMTProtoAccount):
        async def __call__(self, req: Any) -> Any:
            await asyncio.sleep(0.18)
            return await super().__call__(req)

    store = Store(tmp_path / "m4.db")
    owner_id = 10001
    alice_chat = -20001
    store.owner = owner_id
    store.link("wxid_alice", alice_chat, "Alice")
    bot = FakeBotClient()
    driver = _SlowParallelDriver()
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="m4-tok")
    core = BridgeCore(
        config=BridgeConfig(
            tg_api_id=1,
            tg_api_hash="h",
            tg_bot_token="1:A",
            data_dir=tmp_path,
            call_relay_enabled=True,
        ),
        store=store,
        wechat=client,
        bot=bot,
        user=_SlowOwnerAccount(owner_id, username="owner", phone="15550001111"),
        relay=FakeMTProtoAccount(20002, username="relay", phone="15550002222"),
        user_authorized=True,
        relay_authorized=True,
        call_driver=driver,
    )
    sse_task = asyncio.create_task(core.run_sse_loop())

    try:
        t0 = time.monotonic()
        await voip.poll_once()
        await asyncio.wait_for(driver.connected_event.wait(), timeout=2.0)
        elapsed_ring = time.monotonic() - t0
        # Sequential 0.18s + 0.18s would exceed 0.36s; parallel gather completes in ~0.18-0.30s!
        assert driver.ensure_started_called is True
        assert elapsed_ring < 0.34, f"Expected parallel cold-start <0.34s, took {elapsed_ring:.3f}s"

        # Wait until media_ws is ready
        sess: BridgedCallSession | None = None
        for _ in range(50):
            sess = core.calls.active_session
            if sess is not None and sess.media_ws is not None and sess.wx_state == "connected":
                break
            await asyncio.sleep(0.02)
        assert sess is not None and sess.media_ws is not None
        cid = sess.call_id

        # 1. Toggle camera OFF via inline button -> suppresses uplink video frames
        res_cam_off = await core.calls.handle_callback(
            f"{CALL_CALLBACK_PREFIX}camoff:{cid}",
            sender_id=owner_id,
            chat_id=alice_chat,
            msg_id=101,
        )
        assert "关闭" in res_cam_off["toast"]
        assert sess.camera_enabled is False
        assert voip.current_call is not None and voip.current_call.camera_enabled is False

        frame = b"\x55" * ((360 * 640 * 3) // 2)
        await driver.simulate_owner_camera(owner_id, 360, 640, 0, frame)
        await asyncio.sleep(0.04)
        assert backend.uplink_video == []

        # Toggle camera back ON -> uplink frames flow again
        await core.calls.handle_callback(
            f"{CALL_CALLBACK_PREFIX}camon:{cid}",
            sender_id=owner_id,
            chat_id=alice_chat,
            msg_id=101,
        )
        assert sess.camera_enabled is True
        sess.last_ul_video_ts = None
        await driver.simulate_owner_camera(owner_id, 360, 640, 0, frame)
        for _ in range(40):
            if backend.uplink_video:
                break
            await asyncio.sleep(0.02)
        assert len(backend.uplink_video) == 1

        # 2. Tap [📞 切到语音] (`to_voice`) -> clicks "切到语音" (NOT "关闭摄像头"), downgrades both legs to voice!
        atspi.clicked.clear()
        res_voice = await core.calls.handle_callback(
            f"{CALL_CALLBACK_PREFIX}to_voice:{cid}",
            sender_id=owner_id,
            chat_id=alice_chat,
            msg_id=101,
        )
        assert "语音" in res_voice["toast"]
        assert "切到语音" in atspi.clicked
        assert "关闭摄像头" not in atspi.clicked
        assert sess.media == "voice"
        assert voip.current_call.media == "voice"
        assert owner_id in driver.downgraded_users
    finally:
        await core.stop()
        sse_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sse_task
        await client.close()
        await server.stop()
        store.close()


async def test_pillarbox_portrait_in_landscape_and_remote_voice_downgrade_pytgcalls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1) Horizontal pillarbox (9:16 portrait stream centered inside an 800x600 landscape window)
    is detected by detect_i420_letterbox_crop and planar-cropped cleanly by crop_i420_planar.
    2) PyTgCallsP2PDriver.downgrade_to_voice reconfigures play() to AUDIO-only (video_parameters=None)
    and record() to camera=False, and remote SSE call.updated(media='voice') triggers it automatically.
    """
    from wechat_box.voip import crop_i420_planar, detect_i420_letterbox_crop

    # Part 1: 340x600 active portrait content centered inside 800x600 landscape window (230px dark sidebars)
    w, h = 800, 600
    bar_x = 230
    act_w = w - 2 * bar_x  # 340
    row_a = (bytes([20]) * bar_x) + (bytes([95]) * act_w) + (bytes([20]) * bar_x)
    row_b = (bytes([20]) * bar_x) + (bytes([175]) * act_w) + (bytes([20]) * bar_x)
    y_plane = (row_a * (h // 2)) + (row_b * (h - h // 2))
    uv_plane = b"\x80" * ((w * h) // 2)
    pillarbox_frame = y_plane + uv_plane

    pbox = detect_i420_letterbox_crop(pillarbox_frame, w, h)
    assert pbox == (230, 0, 340, 600)
    cropped = crop_i420_planar(pillarbox_frame, w, h, *pbox)
    assert len(cropped) == (340 * 600 * 3) // 2
    assert cropped[0] == 95
    assert cropped[340 * 300] == 175

    # Part 2: PyTgCallsP2PDriver.downgrade_to_voice switches play/record to audio-only & camera=False
    play_calls: list[Any] = []
    record_calls: list[Any] = []

    class _FakeMediaStream:
        def __init__(self, media_path: Any, audio_parameters: Any = None, video_parameters: Any = None) -> None:
            self.media_path = media_path
            self.audio_parameters = audio_parameters
            self.video_parameters = video_parameters

    class _FakeRecordStream:
        def __init__(self, audio: bool = True, audio_parameters: Any = None, camera: bool = False) -> None:
            self.audio = audio
            self.audio_parameters = audio_parameters
            self.camera = camera

    class _FakePyTgCalls:
        def __init__(self, _client: Any) -> None:
            pass

        def on_update(self, _flt: Any = None) -> Callable[[Any], Any]:
            return lambda fn: fn

        async def start(self) -> None:
            pass

        async def play(self, uid: int, stream: Any, config: Any = None) -> None:
            _ = config
            play_calls.append((uid, stream))

        async def record(self, uid: int, stream: Any) -> None:
            record_calls.append((uid, stream))

    fake_ntg = py_types.ModuleType("ntgcalls")
    fake_ntg.VideoRotation = SimpleNamespace(  # type: ignore[attr-defined]
        VIDEO_ROTATION_0=0,
        VIDEO_ROTATION_90=90,
        VIDEO_ROTATION_180=180,
        VIDEO_ROTATION_270=270,
    )
    fake_pytg = py_types.ModuleType("pytgcalls")
    fake_pytg.PyTgCalls = _FakePyTgCalls  # type: ignore[attr-defined]
    fake_pytg.filters = SimpleNamespace(stream_frame=lambda *_a: None, chat_update=lambda *_a: None)  # type: ignore[attr-defined]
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
    fake_types.RecordStream = _FakeRecordStream  # type: ignore[attr-defined]
    fake_raw = py_types.ModuleType("pytgcalls.types.raw")
    fake_raw.AudioParameters = lambda **kw: kw  # type: ignore[attr-defined]
    fake_raw.VideoParameters = lambda **kw: kw  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "ntgcalls", fake_ntg)
    monkeypatch.setitem(sys.modules, "pytgcalls", fake_pytg)
    monkeypatch.setitem(sys.modules, "pytgcalls.exceptions", fake_exc)
    monkeypatch.setitem(sys.modules, "pytgcalls.types", fake_types)
    monkeypatch.setitem(sys.modules, "pytgcalls.types.raw", fake_raw)

    drv = PyTgCallsP2PDriver(relay_client=object())
    assert await drv.connect_p2p(10001, video=True, record_camera=True, video_width=360, video_height=640) == "connected"
    assert record_calls[-1][1].camera is True

    # Remote WeChat friend downgrades video call to voice via SSE call.updated -> triggers downgrade_to_voice!
    store = Store(tmp_path / "remote_dg.db")
    store.owner = 10001
    core = BridgeCore(
        config=BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", data_dir=tmp_path),
        store=store,
        wechat=WeChatdClient(base_url="http://127.0.0.1:9", token="t"),
        bot=FakeBotClient(),
        call_driver=drv,
    )
    try:
        core.calls._session = BridgedCallSession(
            call_id="wxcall_rdg",
            thread_id="wxid_alice",
            peer_name="Alice",
            media="video",
            direction="inbound",
            wx_state="connected",
            tg_state="connected",
            virtual_cam_ready=True,
            owner_id=10001,
            card_chat_id=-20001,
        )
        await core.calls.on_call_updated(
            {
                "call_id": "wxcall_rdg",
                "state": "connected",
                "media": "voice",
                "revision": 4,
            }
        )
        assert core.calls.active_session is not None
        assert core.calls.active_session.media == "voice"
        assert play_calls[-1][0] == 10001
        assert play_calls[-1][1].media_path == 1  # ExternalMedia.AUDIO only (no VIDEO bit)
        assert play_calls[-1][1].video_parameters is None
        assert record_calls[-1][0] == 10001
        assert record_calls[-1][1].camera is False
    finally:
        await core.stop()
        await core.wechat.close()
        store.close()
