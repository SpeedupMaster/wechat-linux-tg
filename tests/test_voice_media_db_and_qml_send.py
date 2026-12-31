"""Regression tests for WeChat 4.x `media_0.db` (`VoiceInfo`) voice extraction and
WeChat Linux 4.1.13 Qt6 QML native voice bar recording (AT-SPI2 + Pillow + Click-to-Record + PulseAudio).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import sqlite3
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import zstandard
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image, ImageDraw

from wechat_box.atspi_tree import (
    AtspiNode,
    LinuxAtspiBackend,
    find_send_button,
    find_voice_button,
)
from wechat_box.db_watcher import DBWatcher
from wechat_box.key_extractor import (
    SQLCIPHER4_PAGE_SIZE,
    SQLCIPHER4_RESERVE_SIZE,
    SQLITE_HEADER_MAGIC,
    derive_sqlcipher4_hmac_key,
)
from wechat_box.process import ProcessSupervisor, SupervisorConfig
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.ui_queue import UIQueue, UIQueueError
from wechat_box.x11_input import JitterConfig, PulseAudioPlayer


def _write_wav(path: Path, duration_sec: float = 1.6, sample_rate: int = 16000) -> Path:
    n_frames = int(round(duration_sec * sample_rate))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x20\x00" * n_frames)
    return path


def _encrypt_sqlite_file_sqlcipher4(plain_db_path: Path, out_enc_path: Path, raw_key: bytes, salt: bytes) -> None:
    """Encrypt a plain SQLite DB (page_size=4096, reserve=80) into valid SQLCipher 4 format."""
    import hmac as hmac_mod

    plain_bytes = plain_db_path.read_bytes()
    assert len(plain_bytes) >= SQLCIPHER4_PAGE_SIZE and len(plain_bytes) % SQLCIPHER4_PAGE_SIZE == 0
    mac_key = derive_sqlcipher4_hmac_key(raw_key, salt)
    reserve_off = SQLCIPHER4_PAGE_SIZE - SQLCIPHER4_RESERVE_SIZE

    enc_pages: list[bytes] = []
    for idx in range(len(plain_bytes) // SQLCIPHER4_PAGE_SIZE):
        pgno = idx + 1
        page = plain_bytes[idx * SQLCIPHER4_PAGE_SIZE : (idx + 1) * SQLCIPHER4_PAGE_SIZE]
        iv = hashlib.sha256(f"iv-{pgno}".encode()).digest()[:16]
        if pgno == 1:
            assert page[:16] == SQLITE_HEADER_MAGIC
            body = page[16:reserve_off]
            prefix = salt
        else:
            body = page[:reserve_off]
            prefix = b""
        enc = Cipher(algorithms.AES(raw_key), modes.CBC(iv)).encryptor()
        ct = enc.update(body) + enc.finalize()
        mac_input = ct + iv + struct.pack("<I", pgno)
        tag = hmac_mod.new(mac_key, mac_input, hashlib.sha512).digest()
        enc_page = prefix + ct + iv + tag
        assert len(enc_page) == SQLCIPHER4_PAGE_SIZE
        enc_pages.append(enc_page)

    out_enc_path.parent.mkdir(parents=True, exist_ok=True)
    out_enc_path.write_bytes(b"".join(enc_pages))


def _render_composer_screenshot(
    *,
    width: int = 1280,
    height: int = 1322,
    include_mic_button: bool = True,
    dark_mode: bool = False,
) -> tuple[bytes, tuple[int, int]]:
    """Render a realistic WeChat 4.1.13 chat window screenshot with `[🎙️]` + `[Send(S)]` in bottom-right."""
    bg_main = (25, 25, 25) if dark_mode else (245, 245, 245)
    bg_composer = (30, 30, 30) if dark_mode else (255, 255, 255)
    btn_fill = (52, 52, 52) if dark_mode else (233, 233, 233)
    glyph_color = (220, 220, 220) if dark_mode else (45, 45, 45)
    send_fill = (7, 193, 96) if not dark_mode else (46, 46, 46)
    send_glyph = (255, 255, 255) if not dark_mode else (7, 193, 96)

    img = Image.new("RGB", (width, height), bg_main)
    draw = ImageDraw.Draw(img)
    # Left sidebar + middle session list + right composer pane
    draw.rectangle([0, 0, 60, height - 1], fill=(46, 46, 46))
    draw.rectangle([61, 0, 300, height - 1], fill=(38, 38, 38) if dark_mode else (235, 235, 235))
    draw.rectangle([301, height - 142, width - 1, height - 1], fill=bg_composer)

    # Send(S) pill at (1152, height - 56, 1236, height - 22) -> 84x34
    sx0, sy0, sx1, sy1 = width - 128, height - 56, width - 44, height - 22
    draw.rectangle([sx0, sy0, sx1, sy1], fill=send_fill)
    draw.rectangle([sx0 + 18, sy0 + 11, sx1 - 18, sy1 - 11], fill=send_glyph)

    # Mic button pill immediately left of Send(S) at (1092, height - 56, 1138, height - 22) -> 46x34
    mx0, my0, mx1, my1 = sx0 - 60, sy0, sx0 - 14, sy1
    if include_mic_button:
        draw.rectangle([mx0, my0, mx1, my1], fill=btn_fill)
        mcx = (mx0 + mx1) // 2
        mcy = (my0 + my1) // 2
        draw.rectangle([mcx - 3, mcy - 8, mcx + 3, mcy + 2], fill=glyph_color)
        draw.rectangle([mcx - 6, mcy + 4, mcx + 6, mcy + 6], fill=glyph_color)
        draw.rectangle([mcx - 1, mcy + 6, mcx + 1, mcy + 10], fill=glyph_color)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), ((mx0 + mx1) // 2, (my0 + my1) // 2)


async def test_wcdb_media_db_voice_info_extraction_async_landing_and_cold_key_recovery(
    tmp_path: Path,
) -> None:
    """WeChat 4.x stores Type 34 SILK blobs in `message/media_0.db` (`VoiceInfo`), NOT loose `.silk` files."""
    acct_dir = tmp_path / "xwechat_files" / "wxid_owner_1234"
    db_storage = acct_dir / "db_storage"
    (db_storage / "contact").mkdir(parents=True)
    (db_storage / "message").mkdir(parents=True)
    (acct_dir / "msg").mkdir(parents=True)

    c_conn = sqlite3.connect(db_storage / "contact" / "contact.db")
    c_conn.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, nick_name TEXT, remark TEXT, verify_flag INTEGER, type INTEGER)"
    )
    c_conn.execute("INSERT INTO contact VALUES ('wxid_owner', '', '我', '', 0, 1)")
    c_conn.execute("INSERT INTO contact VALUES ('wxid_alice', '', 'Alice', '爱丽丝', 0, 3)")
    c_conn.commit()
    c_conn.close()

    friend_tid = "wxid_alice"
    msg_table = f"Msg_{hashlib.md5(friend_tid.encode()).hexdigest()}"
    msg_db_path = db_storage / "message" / "message_0.db"
    m_conn = sqlite3.connect(msg_db_path)
    m_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    m_conn.execute("INSERT INTO Name2Id VALUES (?)", ("wxid_owner",))
    m_conn.execute("INSERT INTO Name2Id VALUES (?)", (friend_tid,))
    m_conn.execute(
        f'CREATE TABLE "{msg_table}" ('
        "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
        "create_time INTEGER, is_sender INTEGER, message_content BLOB, packed_info_data BLOB)"
    )

    # 1. Incoming voice (svr_id = 4783920194837201928)
    svr_in = 4783920194837201928
    # 2. Mobile self-sent voice ("📱 我 (手机端)") with negative signed64 svr_id + Zstd-compressed voice_data
    svr_self_s64 = -8223372036854775001
    # 3. Chunked multi-row `data_index` ('0', '1') voice message
    svr_chunked = 551122334455667788

    xml_328 = '<msg><voicemsg endflag="1" length="5120" voicelength="3280" voiceformat="4" /></msg>'
    m_conn.execute(
        f'INSERT INTO "{msg_table}" VALUES (?, ?, 34, 1735627140, 0, ?, NULL)',
        (101, svr_in, xml_328),
    )
    m_conn.execute(
        f'INSERT INTO "{msg_table}" VALUES (?, ?, 34, 1735627150, 1, ?, NULL)',
        (102, svr_self_s64, xml_328),
    )
    m_conn.execute(
        f'INSERT INTO "{msg_table}" VALUES (?, ?, 34, 1735627160, 0, ?, NULL)',
        (103, svr_chunked, xml_328),
    )
    m_conn.commit()
    m_conn.close()

    silk_in = b"\x02#!SILK_V3_INCOMING_PAYLOAD_BYTES"
    silk_self = b"\x02#!SILK_V3_MOBILE_SELF_SENT_PAYLOAD"
    silk_self_zstd = zstandard.ZstdCompressor().compress(silk_self)
    silk_chunk_0 = b"\x02#!SILK_V3_PART_ZERO_"
    silk_chunk_1 = b"PART_ONE_CONTINUATION"

    # Build encrypted SQLCipher-4 `message/media_0.db` whose key is initially MISSING (cold DB at startup!)
    plain_media_tmp = tmp_path / "plain_media_0.sqlite"
    pm_init = sqlite3.connect(plain_media_tmp)
    pm_init.execute("PRAGMA page_size = 4096")
    pm_init.execute("CREATE TABLE _init(x)")
    pm_init.execute("DROP TABLE _init")
    pm_init.execute("VACUUM")
    pm_init.close()
    raw_hdr = bytearray(plain_media_tmp.read_bytes())
    raw_hdr[20] = SQLCIPHER4_RESERVE_SIZE
    raw_hdr[105:107] = struct.pack(">H", SQLCIPHER4_PAGE_SIZE - SQLCIPHER4_RESERVE_SIZE)
    plain_media_tmp.write_bytes(bytes(raw_hdr))

    pm_conn = sqlite3.connect(plain_media_tmp)
    pm_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    pm_conn.execute("INSERT INTO Name2Id VALUES (?)", (friend_tid,))
    pm_conn.execute(
        "CREATE TABLE VoiceInfo ("
        "chat_name_id INTEGER, create_time INTEGER, local_id INTEGER, "
        "svr_id INTEGER, voice_data BLOB, data_index TEXT DEFAULT '0')"
    )
    pm_conn.execute(
        "INSERT INTO VoiceInfo VALUES (1, 1735627140, 101, ?, ?, '0')",
        (svr_in, silk_in),
    )
    pm_conn.execute(
        "INSERT INTO VoiceInfo VALUES (1, 1735627150, 102, ?, ?, '0')",
        (svr_self_s64, silk_self_zstd),
    )
    pm_conn.execute(
        "INSERT INTO VoiceInfo VALUES (1, 1735627160, 103, ?, ?, '1')",
        (svr_chunked, silk_chunk_1),
    )
    pm_conn.execute(
        "INSERT INTO VoiceInfo VALUES (1, 1735627160, 103, ?, ?, '0')",
        (svr_chunked, silk_chunk_0),
    )
    pm_conn.commit()
    pm_conn.close()

    media_key = bytes.fromhex("33" * 32)
    media_salt = bytes.fromhex("aa55" * 8)
    enc_media_db = db_storage / "message" / "media_0.db"
    _encrypt_sqlite_file_sqlcipher4(plain_media_tmp, enc_media_db, media_key, media_salt)

    key_recover_calls = 0
    pool = SQLCipherPool(db_storage, keys={}, prefer_native=False)

    def _on_demand_keys() -> dict[str, str]:
        nonlocal key_recover_calls
        key_recover_calls += 1
        recovered = {"message/media_0.db": media_key.hex()}
        pool.update_keys(recovered)
        return recovered

    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / ".wxbridge" / "events.db",
        media_root=acct_dir / "msg",
        media_wait_timeout=0.5,
        bootstrap_from_zero=True,
        self_wxid="wxid_owner",
        ensure_db_keys_fn=_on_demand_keys,
    )

    try:
        await watcher.poll_once()
        # Wait briefly if any async media landing task was scheduled
        if watcher._pending_media_tasks:
            await asyncio.gather(*list(watcher._pending_media_tasks))
        events = [ev for ev in watcher.get_events_after(0) if ev["type"] == "message.created"]
        assert len(events) == 3
        assert key_recover_calls >= 1

        by_lid = {int(ev["data"]["local_id"]): ev["data"] for ev in events}
        for lid, expected_bytes in (
            (101, silk_in),
            (102, silk_self),
            (103, silk_chunk_0 + silk_chunk_1),
        ):
            ev_data = by_lid[lid]
            assert ev_data["media"]["available"] is True, f"local_id={lid} marked unavailable!"
            resolved = watcher.resolve_media(f"{friend_tid}:{lid}", tier="full")
            assert resolved is not None
            assert resolved["mime"] == "audio/silk"
            assert Path(resolved["path"]).read_bytes() == expected_bytes

        # 4. Async landing test: message_0.db row arrives BEFORE VoiceInfo lands in plain media_1.db 80ms later
        plain_media1 = db_storage / "message" / "media_1.db"
        m1_conn = sqlite3.connect(plain_media1)
        m1_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        m1_conn.execute("INSERT INTO Name2Id VALUES (?)", (friend_tid,))
        m1_conn.execute(
            "CREATE TABLE VoiceInfo ("
            "chat_name_id INTEGER, create_time INTEGER, local_id INTEGER, "
            "svr_id INTEGER, voice_data BLOB, data_index TEXT DEFAULT '0')"
        )
        m1_conn.commit()
        m1_conn.close()

        svr_delayed = 7788990011223344
        silk_delayed = b"\x02#!SILK_V3_DELAYED_MOBILE_SYNC"
        m_conn2 = sqlite3.connect(msg_db_path)
        m_conn2.execute(
            f'INSERT INTO "{msg_table}" VALUES (?, ?, 34, 1735627190, 1, ?, NULL)',
            (104, svr_delayed, xml_328),
        )
        m_conn2.commit()
        m_conn2.close()

        last_ev_id = watcher.get_events_after(0)[-1]["id"]
        await watcher.poll_once(force=True)
        await asyncio.sleep(0.08)
        m1_conn2 = sqlite3.connect(plain_media1)
        m1_conn2.execute(
            "INSERT INTO VoiceInfo VALUES (1, 1735627190, 104, ?, ?, '0')",
            (svr_delayed, silk_delayed),
        )
        m1_conn2.commit()
        m1_conn2.close()

        if watcher._pending_media_tasks:
            await asyncio.gather(*list(watcher._pending_media_tasks))

        delayed_events = [ev for ev in watcher.get_events_after(last_ev_id) if ev["type"] == "message.created"]
        assert len(delayed_events) == 1
        assert delayed_events[0]["data"]["media"]["available"] is True
        res_delayed = watcher.resolve_media(f"{friend_tid}:104", tier="full")
        assert res_delayed is not None
        assert Path(res_delayed["path"]).read_bytes() == silk_delayed
    finally:
        await watcher.stop()
        pool.close()


async def test_qml_voice_send_static_send_btn_description_pillow_and_click_to_record_timing(
    tmp_path: Path,
) -> None:
    """Covers Qt6 QML voice send failures:
    1) `_snapshot_workspace` preserves `get_description()` tooltip on QML `panel`/`image` nodes.
    2) `find_send_button` & `find_voice_button` support QML `static`/`panel` `Send(S)` + `image`/`panel` mic sibling.
    3) When QML exposes ZERO button nodes in AT-SPI2 (only `Input`), Pillow locates `[🎙️]` left of `[Send(S)]`
       (and returns 501 `voice_unavailable` when `[🎙️]` is absent on WeChat < 4.1.13).
    4) Click-to-Record (`onClicked`) plays WAV *after* `mouse_up` opens the recording bar before clicking Finish.
    """
    # --- Part 1: LinuxAtspiBackend._snapshot_workspace description on QML panel/image ---
    class _QmlAcc:
        def __init__(
            self,
            role: str,
            name: str = "",
            *,
            desc: str = "",
            bounds: tuple[int, int, int, int] = (0, 0, 0, 0),
            states: tuple[str, ...] = ("enabled", "sensitive", "showing", "visible"),
            children: list[_QmlAcc] | None = None,
        ) -> None:
            self._role = role
            self._name = name
            self._desc = desc
            self._bounds = bounds
            self._states = states
            self._children = list(children or [])

        def get_role_name(self) -> str:
            return self._role

        def get_name(self) -> str:
            return self._name

        def get_description(self) -> str:
            return self._desc

        def get_text_iface(self) -> Any:
            return None

        def get_state_set(self) -> Any:
            return SimpleNamespace(get_states=lambda: [SimpleNamespace(value_nick=s) for s in self._states])

        def get_component_iface(self) -> Any:
            x, y, w, h = self._bounds
            return SimpleNamespace(get_extents=lambda _ct: SimpleNamespace(x=x, y=y, width=w, height=h))

        def get_action_iface(self) -> Any:
            return None

        def get_child_count(self) -> int:
            return len(self._children)

        def get_child_at_index(self, i: int) -> _QmlAcc:
            return self._children[i]

    qml_mic_panel = _QmlAcc("panel", "", desc="Hold to Talk", bounds=(1092, 1266, 46, 34))
    qml_send_static = _QmlAcc("static", "Send(S)", bounds=(1152, 1266, 84, 34))
    qml_win = _QmlAcc(
        "frame",
        "微信",
        bounds=(0, 0, 1280, 1322),
        states=("enabled", "active", "showing", "visible"),
        children=[
            _QmlAcc("label", "Alice", bounds=(320, 38, 160, 26)),
            _QmlAcc("list", "Messages", bounds=(301, 81, 978, 1100)),
            _QmlAcc("text", "Input", bounds=(320, 1190, 920, 70), states=("enabled", "editable", "showing", "visible")),
            qml_mic_panel,
            qml_send_static,
        ],
    )
    atspi_backend = LinuxAtspiBackend()
    atspi_backend._atspi = SimpleNamespace(
        CoordType=SimpleNamespace(SCREEN=0),
        get_desktop=lambda _i: _QmlAcc("desktop", "desktop", children=[_QmlAcc("application", "wechat", children=[qml_win])]),
    )
    try:
        snap = atspi_backend.get_chat_workspace_root(include_messages=False, include_chats_list=False)
        assert snap is not None
        assert find_send_button(snap) is not None
        found_mic = find_voice_button(snap)
        assert found_mic is not None
        assert found_mic.bounds == (1092, 1266, 46, 34)
    finally:
        atspi_backend.close()

    # --- Part 2: QML `static` Send(S) + unnamed `image` sibling ---
    unnamed_img_tree = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 1322),
        children=[
            AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 1100)),
            AtspiNode(role="text", name="Input", bounds=(320, 1190, 920, 70), states=frozenset({"visible", "editable"})),
            AtspiNode(role="image", name="", bounds=(1092, 1266, 46, 34)),
            AtspiNode(role="static", name="Send(S)", bounds=(1152, 1266, 84, 34)),
        ],
    )
    assert find_send_button(unnamed_img_tree) is not None
    assert find_voice_button(unnamed_img_tree) is not None
    assert find_voice_button(unnamed_img_tree).bounds == (1092, 1266, 46, 34)  # type: ignore[union-attr]

    # --- Part 3 & 4: Zero AT-SPI button nodes (Pillow fallback) + real Click-to-Record audio capture timing ---
    wav_path = _write_wav(tmp_path / "tg_out.wav", duration_sec=1.5)
    screen_with_mic, expected_mic_center = _render_composer_screenshot(include_mic_button=True)
    screen_no_mic, _ = _render_composer_screenshot(include_mic_button=False)

    state: dict[str, Any] = {
        "screen": screen_no_mic,
        "recording_bar": False,
        "audio_captured_during_recording": False,
        "sent": False,
    }

    def _zero_btn_qml_root() -> AtspiNode:
        extra: list[AtspiNode] = []
        if state["recording_bar"]:
            extra.extend(
                [
                    AtspiNode(role="push button", name="Cancel", bounds=(1030, 1266, 60, 34)),
                    AtspiNode(role="push button", name="Send", bounds=(1100, 1266, 70, 34)),
                ]
            )
        return AtspiNode(
            role="frame",
            name="微信",
            bounds=(0, 0, 1280, 1322),
            states=frozenset({"enabled", "active", "showing", "visible"}),
            children=[
                AtspiNode(role="label", name="Alice", bounds=(320, 38, 160, 26)),
                AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 1100)),
                AtspiNode(
                    role="text",
                    name="Input",
                    bounds=(320, 1190, 920, 70),
                    states=frozenset({"enabled", "editable", "showing", "visible"}),
                ),
                *extra,
            ],
        )

    class _FakeAtspi:
        def get_wechat_root(self) -> AtspiNode:
            return _zero_btn_qml_root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return _zero_btn_qml_root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    down_pt: list[tuple[int, int]] = []

    class _SimX11:
        async def capture_screen_png(self) -> bytes:
            return state["screen"]

        async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
            _ = button
            down_pt.append((x, y))

        async def mouse_up(self, *, button: int = 1) -> None:
            _ = button
            # Real Qt6 QML `onClicked` behavior: recording bar ONLY opens upon mouse_up!
            if down_pt and abs(down_pt[-1][0] - expected_mic_center[0]) <= 18 and abs(down_pt[-1][1] - expected_mic_center[1]) <= 14:
                state["recording_bar"] = True

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            _ = (button, clicks)
            if state["recording_bar"] and (x, y) == (1135, 1283):
                state["recording_bar"] = False
                # WeChat only sends if non-empty audio was captured WHILE recording_bar was open!
                if state["audio_captured_during_recording"]:
                    state["sent"] = True

    class _SimWatcher:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "wxid_alice",
                "search_term": "Alice",
                "expected_titles": ["Alice"],
                "is_group": False,
            }

        def get_max_local_id(self, _tid: str) -> int:
            return 10

        async def wait_for_outbound_message(self, _tid: str, _after: int, *, timeout: float = 1.0) -> dict[str, Any] | None:
            if state["sent"]:
                return {"local_id": 11, "svr_id": "770011", "msg_uid": "wxid_alice:11"}
            await asyncio.sleep(min(0.02, timeout))
            return None

    class _SimPlayer:
        def is_available(self) -> bool:
            return True

        async def play_wav(self, _path: Path) -> None:
            if state["recording_bar"]:
                state["audio_captured_during_recording"] = True

    q = UIQueue(
        atspi=_FakeAtspi(),  # type: ignore[arg-type]
        x11=_SimX11(),  # type: ignore[arg-type]
        watcher=_SimWatcher(),
        audio_player=_SimPlayer(),
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=0.15,
        voice_pre_roll_sec=0.0,
        voice_post_roll_sec=0.0,
    )

    # 3A: WeChat < 4.1.13 screenshot (only Send(S), no mic button) -> cleanly raises 501 voice_unavailable!
    with pytest.raises(UIQueueError) as exc_old:
        await q.send_voice("wxid_alice", wav_path)
    assert exc_old.value.code == "voice_unavailable"
    assert exc_old.value.status_code == 501

    # 3B: WeChat 4.1.13 screenshot with `[🎙️]` + `[Send(S)]` -> locates `[🎙️]` via Pillow AND captures audio after click-to-record opens!
    state["screen"] = screen_with_mic
    res = await q.send_voice("wxid_alice", wav_path)
    assert res["ok"] is True
    assert res["msg_uid"] == "wxid_alice:11"
    assert state["audio_captured_during_recording"] is True


async def test_pulseaudio_container_isolation_and_player_ready_guard(tmp_path: Path) -> None:
    """PulseAudio supervisor runs with `-n` + `module-native-protocol-unix` + isolated `XDG_RUNTIME_DIR`,
    and `PulseAudioPlayer.is_available()` checks `ready_fn` so unready daemon yields 501 `voice_unavailable`.
    """
    sup = ProcessSupervisor(SupervisorConfig(wechat_home=tmp_path / "wechat_home"))
    spawned: list[tuple[str, list[str], dict[str, str] | None]] = []

    async def _fake_spawn_support(name: str, cmd: list[str], env: dict[str, str] | None = None) -> None:
        spawned.append((name, list(cmd), dict(env) if env else None))

    class _DoneProc:
        returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return (b"", b"")

    with (
        patch("wechat_box.process.shutil.which", side_effect=lambda b: f"/usr/bin/{b}"),
        patch.object(sup, "_spawn_support", side_effect=_fake_spawn_support),
        patch("wechat_box.process.asyncio.create_subprocess_exec", AsyncMock(return_value=_DoneProc())),
    ):
        env_in = {"HOME": str(tmp_path / "wechat_home"), "DISPLAY": ":1"}
        await sup._start_pulseaudio_virtual_mic(env_in)

    assert sup.virtual_mic_ready is True
    assert len(spawned) == 1
    pa_name, pa_cmd, pa_env = spawned[0]
    assert pa_name == "pulseaudio"
    assert "-n" in pa_cmd
    assert any("module-native-protocol-unix" in arg for arg in pa_cmd)
    assert pa_env is not None and pa_env.get("XDG_RUNTIME_DIR")
    wx_env = sup.build_wechat_env(env_in)
    assert wx_env.get("PULSE_SOURCE") == "wx_mic"
    assert wx_env.get("XDG_RUNTIME_DIR") == pa_env["XDG_RUNTIME_DIR"]

    ready_flag = {"ok": False}
    player = PulseAudioPlayer(sink_name="wx_spk", ready_fn=lambda: ready_flag["ok"])
    with patch("wechat_box.x11_input.shutil.which", return_value="/usr/bin/paplay"):
        assert player.is_available() is False
        ready_flag["ok"] = True
        assert player.is_available() is True


async def test_e2e_bidirectional_voice_bridge_media_db_to_tg_opus_and_tg_to_qml_native_voice(
    tmp_path: Path,
) -> None:
    """End-to-end `WeChatdServer` <-> `WeChatdClient` <-> `BridgeCore` bidirectional proof:
    1) Mobile WeChat self-sent (`📱 我 (手机端)`) Type 34 voice stored only in `message/media_0.db` (`VoiceInfo`)
       delivers a real Telegram Opus `voice_note=True` bubble (ZERO `音频未落盘` fallback).
    2) Outgoing Telegram voice note records & sends an official WeChat `Type 34` voice message via QML Pillow
       + Click-to-Record (ZERO `voice.m4a` file attachment fallback, and self-echo is deduplicated).
    """
    from tg_bridge.client import WeChatdClient
    from tg_bridge.config import BridgeConfig
    from tg_bridge.core import BridgeCore
    from tg_bridge.store import Store
    from wechat_box.server import WeChatdServer

    acct_dir = tmp_path / "xwechat_files" / "wxid_owner_1234"
    db_storage = acct_dir / "db_storage"
    (db_storage / "contact").mkdir(parents=True)
    (db_storage / "message").mkdir(parents=True)
    (acct_dir / "msg").mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    c_conn = sqlite3.connect(db_storage / "contact" / "contact.db")
    c_conn.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, nick_name TEXT, remark TEXT, verify_flag INTEGER, type INTEGER)"
    )
    c_conn.execute("INSERT INTO contact VALUES ('wxid_owner', '', '我', '', 0, 1)")
    c_conn.execute("INSERT INTO contact VALUES ('wxid_alice', '', 'Alice', '', 0, 3)")
    c_conn.commit()
    c_conn.close()

    friend_tid = "wxid_alice"
    msg_table = f"Msg_{hashlib.md5(friend_tid.encode()).hexdigest()}"
    msg_db = db_storage / "message" / "message_0.db"
    m_conn = sqlite3.connect(msg_db)
    m_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    m_conn.execute("INSERT INTO Name2Id VALUES (?)", ("wxid_owner",))
    m_conn.execute("INSERT INTO Name2Id VALUES (?)", (friend_tid,))
    m_conn.execute(
        f'CREATE TABLE "{msg_table}" ('
        "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
        "create_time INTEGER, is_sender INTEGER, message_content BLOB, packed_info_data BLOB)"
    )
    m_conn.commit()
    m_conn.close()

    media_db = db_storage / "message" / "media_0.db"
    md_conn = sqlite3.connect(media_db)
    md_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    md_conn.execute("INSERT INTO Name2Id VALUES (?)", (friend_tid,))
    md_conn.execute(
        "CREATE TABLE VoiceInfo ("
        "chat_name_id INTEGER, create_time INTEGER, local_id INTEGER, "
        "svr_id INTEGER, voice_data BLOB, data_index TEXT DEFAULT '0')"
    )
    md_conn.commit()
    md_conn.close()

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=acct_dir / "msg",
        poll_interval=0.05,
        media_wait_timeout=0.3,
        bootstrap_from_zero=True,
        self_wxid="wxid_owner",
    )

    screen_with_mic, expected_mic_center = _render_composer_screenshot(include_mic_button=True)
    ui_state = {"recording_bar": False, "captured_wav_bytes": 0, "clipboard_files": []}

    def _qml_root() -> AtspiNode:
        extra = (
            [
                AtspiNode(role="panel", name="取消", bounds=(1030, 1266, 60, 34)),
                AtspiNode(role="static", name="发送", bounds=(1100, 1266, 70, 34)),
            ]
            if ui_state["recording_bar"]
            else []
        )
        return AtspiNode(
            role="frame",
            name="微信",
            bounds=(0, 0, 1280, 1322),
            states=frozenset({"enabled", "active", "showing", "visible"}),
            children=[
                AtspiNode(role="label", name="Alice", bounds=(320, 38, 160, 26)),
                AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 1100)),
                AtspiNode(
                    role="text",
                    name="Input",
                    bounds=(320, 1190, 920, 70),
                    states=frozenset({"enabled", "editable", "showing", "visible"}),
                ),
                *extra,
            ],
        )

    class _Atspi:
        def get_wechat_root(self) -> AtspiNode:
            return _qml_root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return _qml_root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    down_xy: list[tuple[int, int]] = []

    class _X11:
        async def capture_screen_png(self) -> bytes:
            return screen_with_mic

        async def set_clipboard_files(self, paths: Any) -> None:
            ui_state["clipboard_files"].extend(str(p) for p in paths)

        async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
            _ = button
            down_xy.append((x, y))

        async def mouse_up(self, *, button: int = 1) -> None:
            _ = button
            if down_xy and abs(down_xy[-1][0] - expected_mic_center[0]) <= 18:
                ui_state["recording_bar"] = True

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            _ = (button, clicks)
            if ui_state["recording_bar"] and (x, y) == (1135, 1283) and ui_state["captured_wav_bytes"] > 0:
                ui_state["recording_bar"] = False
                c1 = sqlite3.connect(msg_db)
                c1.execute(
                    f'INSERT INTO "{msg_table}" VALUES (202, 8800202, 34, 1735627300, 1, ?, NULL)',
                    ('<msg><voicemsg endflag="1" length="4200" voicelength="2100" voiceformat="4" /></msg>',),
                )
                c1.commit()
                c1.close()
                c2 = sqlite3.connect(media_db)
                c2.execute(
                    "INSERT INTO VoiceInfo VALUES (1, 1735627300, 202, 8800202, ?, '0')",
                    (b"\x02#!SILK_V3_RECORDED_FROM_TG",),
                )
                c2.commit()
                c2.close()

    class _Player:
        def is_available(self) -> bool:
            return True

        async def play_wav(self, path: Path) -> None:
            if ui_state["recording_bar"]:
                ui_state["captured_wav_bytes"] = path.stat().st_size

    atspi = _Atspi()
    ui_queue = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=_X11(),  # type: ignore[arg-type]
        watcher=watcher,
        audio_player=_Player(),
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=2.0,
        switch_settle_sec=0.0,
        voice_pre_roll_sec=0.0,
        voice_post_roll_sec=0.0,
    )
    token = "e2e-voice-token"
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,  # type: ignore[arg-type]
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
    )

    class _FakeBot:
        def __init__(self) -> None:
            self._seq = 500
            self.sent_messages: list[dict[str, Any]] = []
            self.sent_files: list[dict[str, Any]] = []

        async def get_me(self) -> Any:
            return SimpleNamespace(id=999001, username="wxbridge_test_bot")

        async def send_message(self, chat_id: int, text: str, **kw: Any) -> Any:
            self._seq += 1
            self.sent_messages.append({"id": self._seq, "chat_id": chat_id, "text": text, **kw})
            return SimpleNamespace(id=self._seq)

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
            self._seq += 1
            raw = file.read() if hasattr(file, "read") else b""
            self.sent_files.append({"id": self._seq, "chat_id": chat_id, "name": getattr(file, "name", ""), "bytes": raw, **kw})
            return SimpleNamespace(id=self._seq)

    await watcher.start()
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    tg_chat = -1007778889990
    store.link(friend_tid, tg_chat, "Alice")
    bot = _FakeBot()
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
    )
    core = BridgeCore(cfg, store, client, bot)

    async def _fake_silk_to_opus(raw: bytes, **_kw: Any) -> tuple[bytes, float]:
        assert raw == b"\x02#!SILK_V3_FROM_PHONE_WECHAT"
        return b"OggS-converted-opus", 3.28

    fake_wav_buf = io.BytesIO()
    with wave.open(fake_wav_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x18\x00" * 24000)
    fake_seg = [(fake_wav_buf.getvalue(), 1.5)]

    sse_task: asyncio.Task[Any] | None = None
    try:
        with (
            patch("tg_bridge.core.silk_to_opus", side_effect=_fake_silk_to_opus),
            patch("tg_bridge.outbound.sender.tg_voice_to_wav_segments", AsyncMock(return_value=fake_seg)),
        ):
            sse_task = asyncio.create_task(core.run_sse_loop())

            # 1. WeChat mobile self-sent voice (`is_sender=1`) stored ONLY in `message/media_0.db` (`VoiceInfo`)
            c2 = sqlite3.connect(media_db)
            c2.execute(
                "INSERT INTO VoiceInfo VALUES (1, 1735627239, 201, 8800201, ?, '0')",
                (b"\x02#!SILK_V3_FROM_PHONE_WECHAT",),
            )
            c2.commit()
            c2.close()
            c1 = sqlite3.connect(msg_db)
            c1.execute(
                f'INSERT INTO "{msg_table}" VALUES (201, 8800201, 34, 1735627239, 1, ?, NULL)',
                ('<msg><voicemsg endflag="1" length="5120" voicelength="3280" voiceformat="4" /></msg>',),
            )
            c1.commit()
            c1.close()

            for _ in range(50):
                if bot.sent_files:
                    break
                await asyncio.sleep(0.03)

            assert len(bot.sent_files) == 1
            assert bot.sent_files[0]["voice_note"] is True
            assert bot.sent_files[0]["name"] == "voice.ogg"
            assert (bot.sent_files[0].get("caption") or "").startswith("<b>我 (手机端)</b>")
            assert not any("音频未落盘" in m["text"] for m in bot.sent_messages)

            # 2. Outgoing Telegram voice note -> recorded natively in WeChat (zero `voice.m4a` paste!)
            out_res = await core.handle_tg_outgoing(
                tg_chat=tg_chat,
                tg_msg_id=901,
                media_kind="voice",
                media_bytes=b"OggS-tg-outgoing-voice",
                voice_duration=1.5,
            )
            assert out_res is not None
            assert out_res["ok"] is True
            assert out_res["msg_uid"] == f"{friend_tid}:202"
            assert ui_state["captured_wav_bytes"] > 1000
            assert ui_state["clipboard_files"] == []

            # Give SSE loop time to poll outbound local_id=202 and verify echo deduplication!
            await asyncio.sleep(0.2)
            assert len(bot.sent_files) == 1
            assert len(bot.sent_messages) == 0
    finally:
        if sse_task is not None:
            sse_task.cancel()
            try:
                await sse_task
            except asyncio.CancelledError:
                pass
        await client.close()
        store.close()
        await server.stop()
        await watcher.stop()
        pool.close()


def _render_active_recording_bar_screenshot(
    *,
    width: int = 1280,
    height: int = 1322,
    dark_mode: bool = False,
) -> tuple[bytes, tuple[int, int], tuple[int, int]]:
    """Render WeChat 4.1.13 icon-only `[ (×)  [ 60\" ((•  (↑) ] ]` recording bar (measured from real X11 desktop)."""
    bg_main = (25, 25, 25) if dark_mode else (250, 250, 250)
    bg_composer = (30, 30, 30) if dark_mode else (250, 250, 250)
    pill_fill = (52, 52, 54) if dark_mode else (238, 238, 240)
    glyph_dark = (210, 210, 210) if dark_mode else (72, 72, 72)
    green_send = (63, 197, 115)

    img = Image.new("RGB", (width, height), bg_main)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, 60, height - 1], fill=(46, 46, 46))
    draw.rectangle([61, 0, 300, height - 1], fill=(38, 38, 38) if dark_mode else (235, 235, 235))
    draw.rectangle([301, height - 142, width - 1, height - 1], fill=bg_composer)

    cy = height - 41
    # Pill `[ 60" ((•  (↑) ]`: width=223, height=42 -> x in [width-248, width-26]
    px0, py0, px1, py1 = width - 248, cy - 21, width - 26, cy + 21
    draw.rounded_rectangle([px0, py0, px1, py1], radius=20, fill=pill_fill)
    # Center duration + wave glyph inside pill (around where old mic button used to be!)
    mid_x = (px0 + px1) // 2 - 10
    draw.rectangle([mid_x - 16, cy - 6, mid_x + 4, cy + 6], fill=glyph_dark)
    draw.rectangle([mid_x + 14, cy - 7, mid_x + 22, cy + 7], fill=glyph_dark)

    # Green `(↑)` circle at right end of pill: 28x29 circle centered at (px1 - 19, cy)
    gx_c = px1 - 19
    draw.ellipse([gx_c - 14, cy - 14, gx_c + 14, cy + 14], fill=green_send)
    draw.line([(gx_c, cy + 7), (gx_c, cy - 7)], fill=(255, 255, 255), width=2)

    # Grey `(×)` Cancel circle 10px left of pill: 28x28 centered at (px0 - 24, cy)
    cx_c = px0 - 24
    draw.ellipse([cx_c - 14, cy - 14, cx_c + 14, cy + 14], fill=pill_fill)
    draw.line([(cx_c - 5, cy - 5), (cx_c + 5, cy + 5)], fill=glyph_dark, width=2)
    draw.line([(cx_c - 5, cy + 5), (cx_c + 5, cy - 5)], fill=glyph_dark, width=2)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), (gx_c, cy), (cx_c, cy)


async def test_qml_voice_recording_bar_icon_only_green_send_stale_cleanup_and_timeout_cancel(
    tmp_path: Path,
) -> None:
    """Reproduces production TG->WeChat voice send failures on WeChat Linux 4.1.13:
    1) Stale `60\"` icon-only `[ (×)  60\" ((•  (↑) ]` recording bar already stuck open before sending.
    2) AT-SPI finds unnamed `[🎙️]` sibling left of `Send(S)`, while active recording bar exposes ZERO AT-SPI nodes
       and its green `(↑)` Send circle sits ~105px to the RIGHT of `[🎙️]` (clicking `[🎙️]` hits pill body!).
    3) WAV is played ONCE while the recording bar is open (accurate duration), then green `(↑)` is clicked.
    4) If DB confirmation times out while recording bar is open, `(×)` Cancel is clicked so WeChat never runs to `60\"`.
    """
    wav_path = _write_wav(tmp_path / "tg_2s.wav", duration_sec=2.0)
    normal_png, expected_mic_center = _render_composer_screenshot(include_mic_button=True)
    rec_png, green_send_center, cancel_center = _render_active_recording_bar_screenshot()

    state: dict[str, Any] = {
        "recording_bar": True,  # Starts with a STALE 60" recording bar already open!
        "play_calls_total": 0,
        "play_calls_during_rec": 0,
        "sent": False,
        "simulate_db_failure": False,
        "cancelled_count": 0,
    }

    def _build_qml_root() -> AtspiNode:
        composer_nodes: list[AtspiNode] = []
        if not state["recording_bar"]:
            # AT-SPI exposes unnamed QML image mic + static Send(S), so `find_voice_button` succeeds WITHOUT Pillow!
            composer_nodes.extend(
                [
                    AtspiNode(
                        role="image",
                        name="",
                        bounds=(expected_mic_center[0] - 23, expected_mic_center[1] - 17, 46, 34),
                    ),
                    AtspiNode(
                        role="static",
                        name="Send(S)",
                        bounds=(expected_mic_center[0] + 37, expected_mic_center[1] - 17, 84, 34),
                    ),
                ]
            )
        # When `recording_bar` is True, QML exposes ZERO recording bar nodes in AT-SPI2!
        return AtspiNode(
            role="frame",
            name="WeChat",
            bounds=(0, 0, 1280, 1322),
            states=frozenset({"enabled", "active", "showing", "visible"}),
            children=[
                AtspiNode(role="label", name="File Transfer", bounds=(320, 38, 180, 26)),
                AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 1099)),
                AtspiNode(
                    role="text",
                    name="Input",
                    bounds=(320, 1190, 920, 70),
                    states=frozenset({"enabled", "editable", "showing", "visible"}),
                ),
                *composer_nodes,
            ],
        )

    class _Atspi:
        def get_wechat_root(self) -> AtspiNode:
            return _build_qml_root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return _build_qml_root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    down_xy: list[tuple[int, int]] = []

    class _X11:
        async def capture_screen_png(self) -> bytes:
            return rec_png if state["recording_bar"] else normal_png

        async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
            _ = button
            down_xy.append((x, y))

        async def mouse_up(self, *, button: int = 1) -> None:
            _ = button
            if (
                not state["recording_bar"]
                and down_xy
                and abs(down_xy[-1][0] - expected_mic_center[0]) <= 20
                and abs(down_xy[-1][1] - expected_mic_center[1]) <= 16
            ):
                state["recording_bar"] = True

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            _ = (button, clicks)
            if state["recording_bar"]:
                if abs(x - cancel_center[0]) <= 15 and abs(y - cancel_center[1]) <= 15:
                    state["recording_bar"] = False
                    state["cancelled_count"] += 1
                    return
                if abs(x - green_send_center[0]) <= 15 and abs(y - green_send_center[1]) <= 15:
                    if not state["simulate_db_failure"] and state["play_calls_during_rec"] > 0:
                        state["recording_bar"] = False
                        state["sent"] = True
                    return
            elif abs(x - expected_mic_center[0]) <= 20 and abs(y - expected_mic_center[1]) <= 16:
                state["recording_bar"] = True

    class _Watcher:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "filehelper",
                "search_term": "File Transfer",
                "expected_titles": ["文件传输助手", "File Transfer"],
                "is_group": False,
            }

        def get_max_local_id(self, _tid: str) -> int:
            return 50

        async def wait_for_outbound_message(self, _tid: str, _after: int, *, timeout: float = 1.0) -> dict[str, Any] | None:
            if state["sent"]:
                return {"local_id": 51, "svr_id": "990051", "msg_uid": "filehelper:51"}
            await asyncio.sleep(min(0.02, timeout))
            return None

    class _Player:
        def is_available(self) -> bool:
            return True

        async def play_wav(self, _path: Path) -> None:
            state["play_calls_total"] += 1
            if state["recording_bar"]:
                state["play_calls_during_rec"] += 1

    q = UIQueue(
        atspi=_Atspi(),  # type: ignore[arg-type]
        x11=_X11(),  # type: ignore[arg-type]
        watcher=_Watcher(),
        audio_player=_Player(),
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=0.15,
        switch_settle_sec=0.0,
        voice_pre_roll_sec=0.0,
        voice_post_roll_sec=0.0,
    )

    # 1) Cancels stale `60"` bar first, opens fresh recording bar, plays WAV ONCE while open, clicks green `(↑)`!
    res = await q.send_voice("filehelper", wav_path)
    assert res["ok"] is True
    assert res["msg_uid"] == "filehelper:51"
    assert state["cancelled_count"] == 1
    assert state["play_calls_total"] == 1
    assert state["play_calls_during_rec"] == 1
    assert state["recording_bar"] is False

    # 2) On DB timeout while recording bar remains open, clicks `(×)` Cancel so WeChat never runs to `60"`!
    state.update(
        {
            "recording_bar": False,
            "play_calls_total": 0,
            "play_calls_during_rec": 0,
            "sent": False,
            "simulate_db_failure": True,
            "cancelled_count": 0,
        }
    )
    with pytest.raises(UIQueueError) as exc_to:
        await q.send_voice("filehelper", wav_path)
    assert exc_to.value.code == "db_confirm_timeout"
    assert state["recording_bar"] is False
    assert state["cancelled_count"] >= 1


def _render_live_waveform_recording_bar_screenshot(
    *,
    width: int = 1280,
    height: int = 1322,
    dark_mode: bool = False,
    tall_bars: bool = False,
) -> tuple[bytes, tuple[int, int], tuple[int, int]]:
    """Render WeChat 4.1.13 active `[ (×)  [ .........  (↑) ] ]` recording bar with live green waveform dots/bars.

    Geometry and RGB colors match the real Linux WeChat 4.1.13 active recording bar where the
    rightmost green waveform dots sit ~124px left of the window right edge (inside `win_right - 140`).
    """
    bg_main = (25, 25, 25) if dark_mode else (250, 250, 250)
    bg_composer = (30, 30, 30) if dark_mode else (250, 250, 250)
    pill_fill = (52, 52, 54) if dark_mode else (238, 238, 240)
    cancel_fill = (58, 58, 60) if dark_mode else (230, 230, 230)
    glyph_dark = (210, 210, 210) if dark_mode else (70, 70, 70)
    green_dot = (0, 195, 117)
    green_send = (0, 195, 117)

    img = Image.new("RGB", (width, height), bg_main)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, 60, height - 1], fill=(46, 46, 46))
    draw.rectangle([61, 0, 300, height - 1], fill=(38, 38, 38) if dark_mode else (235, 235, 235))
    draw.rectangle([301, height - 142, width - 1, height - 1], fill=bg_composer)

    cy = height - 42
    # Pill `[ .........  (↑) ]`: width=250, height=42 -> x in [width-274, width-25]
    px0, py0, px1, py1 = width - 274, cy - 21, width - 25, cy + 21
    draw.rounded_rectangle([px0, py0, px1, py1], radius=21, fill=pill_fill)

    # 8 live green waveform dots/bars inside the pill: rightmost dot at width-124 (inside win_right-140!)
    dot_xs = [width - 178 + i * 7 + (i // 2) for i in range(8)]
    bar_half_heights = [3, 6, 9, 5, 10, 7, 4, 8] if tall_bars else [1] * 8
    for dx, hh in zip(dot_xs, bar_half_heights, strict=True):
        draw.rectangle([dx, cy - hh, dx + 2, cy + hh], fill=green_dot)

    # Circular green `(↑)` send button at right end of pill: 32x32 centered at (width-48, cy)
    gx_c = width - 48
    draw.ellipse([gx_c - 15, cy - 15, gx_c + 16, cy + 16], fill=green_send)
    draw.line([(gx_c, cy + 7), (gx_c, cy - 7)], fill=(255, 255, 255), width=2)
    draw.line([(gx_c - 5, cy - 2), (gx_c, cy - 7), (gx_c + 5, cy - 2)], fill=(255, 255, 255), width=2)

    # Grey `(×)` Cancel circle 10px left of pill: 33x33 centered at (px0 - 26, cy)
    cx_c = px0 - 26
    draw.ellipse([cx_c - 16, cy - 16, cx_c + 16, cy + 16], fill=cancel_fill)
    draw.line([(cx_c - 5, cy - 5), (cx_c + 5, cy + 5)], fill=glyph_dark, width=2)
    draw.line([(cx_c - 5, cy + 5), (cx_c + 5, cy - 5)], fill=glyph_dark, width=2)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), (gx_c, cy), (cx_c, cy)


def test_find_voice_recording_bar_pillow_with_live_green_waveform_dots_and_bars() -> None:
    """`find_voice_recording_bar_pillow` must isolate circular green `(↑)` from live green waveform dots/bars
    inside the active recording pill while still rejecting rectangular green `[Send(S)]` composer buttons.
    """
    from wechat_box.ui.pillow_fallback import find_voice_recording_bar_pillow

    for dark_mode in (False, True):
        for tall_bars in (False, True):
            rec_png, expected_send, expected_cancel = _render_live_waveform_recording_bar_screenshot(
                dark_mode=dark_mode,
                tall_bars=tall_bars,
            )
            pts = find_voice_recording_bar_pillow(
                rec_png,
                input_bounds=(320, 1190, 920, 70),
                window_bounds=(0, 0, 1280, 1322),
            )
            assert pts is not None, f"Failed for dark_mode={dark_mode}, tall_bars={tall_bars}"
            assert abs(pts["send"][0] - expected_send[0]) <= 3
            assert abs(pts["send"][1] - expected_send[1]) <= 3
            assert abs(pts["cancel"][0] - expected_cancel[0]) <= 4
            assert abs(pts["cancel"][1] - expected_cancel[1]) <= 3

    # Negative check: normal composer with a rectangular green `[Send(S)]` button must NOT match
    normal_png, _mic = _render_composer_screenshot(include_mic_button=True, dark_mode=False)
    assert (
        find_voice_recording_bar_pillow(
            normal_png,
            input_bounds=(320, 1190, 920, 70),
            window_bounds=(0, 0, 1280, 1322),
        )
        is None
    )


async def test_qml_voice_send_with_live_green_waveform_bar_clicks_send_and_cancels_on_timeout(
    tmp_path: Path,
) -> None:
    """Reproduces the live-recording bug where green waveform dots caused Pillow detection to return None,
    making `send_voice` click `btn_coords` (pill body / dots) and fail to cancel on timeout (running to 60s).
    """
    wav_path = _write_wav(tmp_path / "tg_live_2s.wav", duration_sec=2.0)
    normal_png, expected_mic_center = _render_composer_screenshot(include_mic_button=True)
    rec_png, green_send_center, cancel_center = _render_live_waveform_recording_bar_screenshot()

    # Partially transitioned frame (`[🎙️]` + `[Send(S)]` replaced by pill, `(↑)` not painted yet)
    partial_img = Image.open(io.BytesIO(normal_png)).convert("RGB")
    pdraw = ImageDraw.Draw(partial_img)
    pdraw.rectangle(
        [expected_mic_center[0] - 80, expected_mic_center[1] - 20, 1280 - 25, expected_mic_center[1] + 20],
        fill=(238, 238, 240),
    )
    partial_buf = io.BytesIO()
    partial_img.save(partial_buf, format="PNG")
    partial_png = partial_buf.getvalue()

    state: dict[str, Any] = {
        "recording_bar": False,
        "capture_calls_while_rec": 0,
        "delay_first_rec_frame": False,
        "play_calls_during_rec": 0,
        "sent": False,
        "simulate_db_failure": False,
        "cancelled_count": 0,
        "clicks": [],
    }

    def _build_root() -> AtspiNode:
        # No AT-SPI mic/send nodes -> Pillow locates mic (`pre_screen` is set, exercising `bar_changed` path!)
        return AtspiNode(
            role="frame",
            name="WeChat",
            bounds=(0, 0, 1280, 1322),
            states=frozenset({"enabled", "active", "showing", "visible"}),
            children=[
                AtspiNode(role="label", name="File Transfer", bounds=(320, 38, 180, 26)),
                AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 1099)),
                AtspiNode(
                    role="text",
                    name="Input",
                    bounds=(320, 1190, 920, 70),
                    states=frozenset({"enabled", "editable", "showing", "visible"}),
                ),
            ],
        )

    class _Atspi:
        def get_wechat_root(self) -> AtspiNode:
            return _build_root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return _build_root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    down_xy: list[tuple[int, int]] = []

    class _X11:
        async def capture_screen_png(self) -> bytes:
            if not state["recording_bar"]:
                return normal_png
            state["capture_calls_while_rec"] += 1
            if state["delay_first_rec_frame"] and state["capture_calls_while_rec"] == 1:
                return partial_png
            return rec_png

        async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
            _ = button
            down_xy.append((x, y))

        async def mouse_up(self, *, button: int = 1) -> None:
            _ = button
            if (
                not state["recording_bar"]
                and down_xy
                and abs(down_xy[-1][0] - expected_mic_center[0]) <= 20
                and abs(down_xy[-1][1] - expected_mic_center[1]) <= 16
            ):
                state["recording_bar"] = True

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            _ = (button, clicks)
            state["clicks"].append((x, y))
            if state["recording_bar"]:
                if abs(x - cancel_center[0]) <= 15 and abs(y - cancel_center[1]) <= 15:
                    state["recording_bar"] = False
                    state["cancelled_count"] += 1
                    return
                if abs(x - green_send_center[0]) <= 15 and abs(y - green_send_center[1]) <= 15:
                    if not state["simulate_db_failure"] and state["play_calls_during_rec"] > 0:
                        state["recording_bar"] = False
                        state["sent"] = True
                    return

    class _Watcher:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "filehelper",
                "search_term": "File Transfer",
                "expected_titles": ["文件传输助手", "File Transfer"],
                "is_group": False,
            }

        def get_max_local_id(self, _tid: str) -> int:
            return 80

        async def wait_for_outbound_message(self, _tid: str, _after: int, *, timeout: float = 1.0) -> dict[str, Any] | None:
            if state["sent"]:
                return {"local_id": 81, "svr_id": "990081", "msg_uid": "filehelper:81"}
            await asyncio.sleep(min(0.02, timeout))
            return None

    class _Player:
        def is_available(self) -> bool:
            return True

        async def play_wav(self, _path: Path) -> None:
            if state["recording_bar"]:
                state["play_calls_during_rec"] += 1

    q = UIQueue(
        atspi=_Atspi(),  # type: ignore[arg-type]
        x11=_X11(),  # type: ignore[arg-type]
        watcher=_Watcher(),
        audio_player=_Player(),
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=0.15,
        switch_settle_sec=0.0,
        voice_pre_roll_sec=0.0,
        voice_post_roll_sec=0.0,
    )

    # 1) Normal live recording bar with green waveform dots: clicks green `(↑)` send button, NOT mic/dots!
    res = await q.send_voice("filehelper", wav_path)
    assert res["ok"] is True
    assert state["recording_bar"] is False
    assert state["play_calls_during_rec"] == 1
    assert any(abs(x - green_send_center[0]) <= 5 and abs(y - green_send_center[1]) <= 5 for x, y in state["clicks"])

    # 2) Delayed recording-bar render (`bar_changed` triggered on partial frame): re-detects `(↑)` after WAV!
    state.update(
        {
            "recording_bar": False,
            "capture_calls_while_rec": 0,
            "delay_first_rec_frame": True,
            "play_calls_during_rec": 0,
            "sent": False,
            "simulate_db_failure": False,
            "cancelled_count": 0,
            "clicks": [],
        }
    )
    res2 = await q.send_voice("filehelper", wav_path)
    assert res2["ok"] is True
    assert state["recording_bar"] is False
    assert state["play_calls_during_rec"] == 1

    # 3) On DB timeout while live green-waveform recording bar is open, clicks `(×)` Cancel to stop recording!
    state.update(
        {
            "recording_bar": False,
            "capture_calls_while_rec": 0,
            "delay_first_rec_frame": False,
            "play_calls_during_rec": 0,
            "sent": False,
            "simulate_db_failure": True,
            "cancelled_count": 0,
            "clicks": [],
        }
    )
    with pytest.raises(UIQueueError) as exc_to:
        await q.send_voice("filehelper", wav_path)
    assert exc_to.value.code == "db_confirm_timeout"
    assert state["recording_bar"] is False
    assert state["cancelled_count"] >= 1



