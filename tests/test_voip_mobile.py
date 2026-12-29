"""Mobile-first uplink virtual camera: portrait 9:16 output and orientation-aware `auto` fit.

WeChat peers are almost always on phones, which render the remote camera full-screen in portrait
(aspect-fill). A landscape 4:3 virtual camera therefore gets cropped a second time on the peer's
phone. These tests pin the mobile-first defaults:
- `voip_uplink_orientation = "portrait"` -> virtual camera is 9:16 (240x426 / 360x640 / 480x854 / 720x1280).
- `voip_uplink_fit = "auto"` -> crop when TG input and output share orientation (minimal loss),
  pad when they differ (e.g. TG user turns the phone sideways) so nothing is cut off.
"""

from __future__ import annotations

import asyncio
import shutil
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_voip_vcam import _FakeAtspi, _FakeSubprocess, _FakeWatcher, _FakeX11, _make_main_tree

from wechat_box.config import load_daemon_config
from wechat_box.ui_queue import UIQueue
from wechat_box.voip import (
    VoipManager,
    _build_uplink_video_vf,
    normalize_voip_uplink_fit,
    normalize_voip_uplink_orientation,
    resolve_voip_uplink_dimensions,
    resolve_voip_video_profile,
)
from wechat_box.x11_input import JitterConfig

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_resolve_uplink_dimensions_portrait_default_and_landscape_legacy() -> None:
    assert resolve_voip_uplink_dimensions("240p") == (240, 426)
    assert resolve_voip_uplink_dimensions("360p") == (360, 640)
    assert resolve_voip_uplink_dimensions("480p") == (480, 854)
    assert resolve_voip_uplink_dimensions("720p") == (720, 1280)
    assert resolve_voip_uplink_dimensions(resolve_voip_video_profile("360p"), "portrait") == (360, 640)
    # Landscape keeps the legacy webcam-style sizes
    assert resolve_voip_uplink_dimensions("240p", "landscape") == (426, 240)
    assert resolve_voip_uplink_dimensions("360p", "landscape") == (640, 480)
    assert resolve_voip_uplink_dimensions("720p", "landscape") == (1280, 720)


def test_normalize_uplink_orientation_and_fit() -> None:
    assert normalize_voip_uplink_orientation(None) == "portrait"
    assert normalize_voip_uplink_orientation("LANDSCAPE") == "landscape"
    assert normalize_voip_uplink_orientation("sideways") == "portrait"
    assert normalize_voip_uplink_fit(None) == "auto"
    assert normalize_voip_uplink_fit("stretch") == "auto"
    assert normalize_voip_uplink_fit("Crop") == "crop"
    assert normalize_voip_uplink_fit("pad") == "pad"


def test_auto_fit_crops_same_orientation_and_pads_orientation_mismatch() -> None:
    # Phone portrait 9:16 into portrait 9:16 -> pure scale, nothing lost
    assert _build_uplink_video_vf(720, 1280, 0, 360, 640) == "scale=360:640:flags=fast_bilinear"
    # Sensor-native landscape frame rotated 90 deg -> portrait 9:16 -> pure scale
    assert _build_uplink_video_vf(1280, 720, 90, 360, 640) == "transpose=1,scale=360:640:flags=fast_bilinear"
    # Portrait 3:4 into portrait 9:16 (same orientation) -> crop the thin side bands
    assert _build_uplink_video_vf(480, 640, 0, 360, 640) == (
        "scale=360:640:force_original_aspect_ratio=increase:flags=fast_bilinear,crop=360:640"
    )
    # TG user turned the phone sideways: landscape into portrait -> pad, keep the whole picture
    assert _build_uplink_video_vf(640, 360, 0, 360, 640) == (
        "scale=360:640:force_original_aspect_ratio=decrease:flags=fast_bilinear,pad=360:640:(ow-iw)/2:(oh-ih)/2"
    )
    # Default fit is auto
    assert _build_uplink_video_vf(640, 360, 0, 360, 640) == _build_uplink_video_vf(640, 360, 0, 360, 640, fit="auto")
    # Explicit modes still force their behaviour regardless of orientation
    assert "crop=360:640" in _build_uplink_video_vf(640, 360, 0, 360, 640, fit="crop")
    assert "pad=360:640" in _build_uplink_video_vf(480, 640, 0, 360, 640, fit="pad")


def test_config_uplink_orientation_and_auto_fit_defaults(tmp_path: Path) -> None:
    missing = tmp_path / "missing.toml"
    cfg = load_daemon_config(env={"WECHATD_TOKEN": "t"}, config_path=missing)
    assert cfg.voip_uplink_orientation == "portrait"
    assert cfg.voip_uplink_fit == "auto"

    toml_file = tmp_path / "cfg.toml"
    toml_file.write_text('[media]\nvoip_uplink_orientation = "landscape"\nvoip_uplink_fit = "pad"\n', encoding="utf-8")
    cfg_toml = load_daemon_config(env={"WECHATD_TOKEN": "t"}, config_path=toml_file)
    assert cfg_toml.voip_uplink_orientation == "landscape"
    assert cfg_toml.voip_uplink_fit == "pad"

    cfg_env = load_daemon_config(
        env={"WECHATD_TOKEN": "t", "VOIP_UPLINK_ORIENTATION": "Portrait", "VOIP_UPLINK_FIT": "crop"},
        config_path=toml_file,
    )
    assert cfg_env.voip_uplink_orientation == "portrait"
    assert cfg_env.voip_uplink_fit == "crop"

    cfg_bad = load_daemon_config(
        env={"WECHATD_TOKEN": "t", "VOIP_UPLINK_ORIENTATION": "diagonal", "VOIP_UPLINK_FIT": "stretch"},
        config_path=missing,
    )
    assert cfg_bad.voip_uplink_orientation == "portrait"
    assert cfg_bad.voip_uplink_fit == "auto"

    with (REPO_ROOT / "config.example.toml").open("rb") as fh:
        example = tomllib.load(fh)
    assert example["media"]["voip_uplink_orientation"] == "portrait"
    assert example["media"]["voip_uplink_fit"] == "auto"


@pytest.mark.parametrize(
    ("orientation_kw", "expected_size", "expected_wh"),
    [
        ({}, "360x640", (360, 640)),
        ({"uplink_orientation": "landscape"}, "640x480", (640, 480)),
    ],
)
async def test_video_dial_virtual_cam_uses_configured_orientation(
    monkeypatch: pytest.MonkeyPatch,
    orientation_kw: dict[str, Any],
    expected_size: str,
    expected_wh: tuple[int, int],
) -> None:
    spawned: list[_FakeSubprocess] = []

    async def _fake_exec(*cmd: str, **_kwargs: Any) -> _FakeSubprocess:
        proc = _FakeSubprocess(list(cmd))
        spawned.append(proc)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    watcher = _FakeWatcher()
    atspi = _FakeAtspi(_make_main_tree("Alice"))
    ui = UIQueue(atspi=atspi, x11=_FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    fake_sup = SimpleNamespace(
        is_wechat_running=True,
        virtual_cam_ready=True,
        resolved_v4l2_device="/dev/video0",
        config=SimpleNamespace(display=":1", vnc_geometry="1280x800"),
    )
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        video_quality="360p",
        **orientation_kw,
    )
    try:
        snap = voip.get_snapshot()
        assert snap["uplink_orientation"] == orientation_kw.get("uplink_orientation", "portrait")
        assert (snap["uplink_width"], snap["uplink_height"]) == expected_wh
        assert snap["uplink_fit"] == "auto"

        await voip.dial("wxid_alice", media="video")
        for _ in range(40):
            if spawned and spawned[0].stdin.chunks:
                break
            await asyncio.sleep(0.02)
        assert len(spawned) == 1
        writer = spawned[0]
        assert writer.is_v4l2_writer
        assert expected_size in writer.cmd
        frame_bytes = (expected_wh[0] * expected_wh[1] * 3) // 2
        assert len(b"".join(writer.stdin.chunks)) >= frame_bytes

        backend = voip._default_media_backend()
        assert backend.uplink_orientation == orientation_kw.get("uplink_orientation", "portrait")
        await voip.hangup()
    finally:
        await voip.stop()
