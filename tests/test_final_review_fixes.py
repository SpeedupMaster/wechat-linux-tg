"""TDD regression suite for Final Code Review Critical & Important findings."""
from __future__ import annotations

import asyncio
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import tg_bridge.webapp.net as net_mod
import wechat_box.process as proc_mod
from tg_bridge.client import WeChatdClient
from tg_bridge.commands import CommandRouter
from tg_bridge.config import BridgeConfig, load_config
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode
from wechat_box.process import Tun2SocksManager, query_visible_x11_windows_with_pids
from wechat_box.ui.locators_chat import _has_open_mention_popup
from wechat_box.ui.queue import UIQueue
from wechat_box.voip import VoipManager
from wechat_box.x11_input import JitterConfig


@pytest.mark.asyncio
async def test_critical1_untitled_x11_voip_window_not_dropped_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_subproc_run(cmd: list[str], **_kwargs: Any) -> Any:
        if cmd[:3] == ["xdotool", "search", "--onlyvisible"]:
            return SimpleNamespace(returncode=0, stdout="1001\n1002\n", stderr="")
        if cmd[:2] == ["xdotool", "getwindowpid"]:
            return SimpleNamespace(returncode=0, stdout="100\n", stderr="")
        if cmd[:2] == ["xdotool", "getwindowname"]:
            wid = cmd[2]
            return SimpleNamespace(returncode=0, stdout=("微信\n" if wid == "1001" else "\n"), stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(proc_mod.shutil, "which", lambda name: "/usr/bin/xdotool" if name == "xdotool" else None)
    monkeypatch.setattr(subprocess, "run", _fake_subproc_run)

    ringing_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="",
                bounds=(480, 200, 320, 420),
                children=[
                    AtspiNode(role="label", name="Alice", bounds=(520, 240, 120, 30)),
                    AtspiNode(role="label", name="邀请你语音通话", bounds=(500, 290, 200, 30)),
                    AtspiNode(role="push button", name="挂断", bounds=(510, 520, 80, 40)),
                    AtspiNode(role="push button", name="接听", bounds=(630, 520, 80, 40)),
                ],
            )
        ],
    )
    atspi_calls = 0

    def _get_root() -> AtspiNode:
        nonlocal atspi_calls
        atspi_calls += 1
        return ringing_tree

    events: list[tuple[str, dict[str, Any]]] = []
    watcher = SimpleNamespace(
        emit_event=lambda kind, payload: events.append((kind, payload)),
        resolve_voip_peer_thread=lambda name: ("wxid_alice", False) if name == "Alice" else ("", False),
    )
    voip = VoipManager(
        atspi=SimpleNamespace(get_wechat_root=_get_root),  # type: ignore[arg-type]
        watcher=watcher,
        supervisor=SimpleNamespace(is_wechat_running=True),
        online=True,
        visible_windows_fn=lambda: query_visible_x11_windows_with_pids(":99"),
    )

    await voip.poll_once()
    assert atspi_calls == 1
    assert any(kind == "call.offered" for kind, _ in events)


def test_critical2_config_toml_unreadable_falls_back_or_stages_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entrypoint = Path("docker/bridge-entrypoint.sh").read_text(encoding="utf-8")
    assert "WXBRIDGE_CONFIG" in entrypoint
    assert "HOME=" in entrypoint

    locked_toml = tmp_path / "config.toml"
    locked_toml.write_text('[telegram]\napi_id = 99\napi_hash = "x"\nbot_token = "9:Z"\n', encoding="utf-8")
    orig_open = Path.open

    def _deny_toml_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == locked_toml:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _deny_toml_open)

    # 1. When env vars supply credentials, unreadable config.toml falls back cleanly instead of crash-looping
    cfg = load_config(
        toml_path=locked_toml,
        dotenv_path=None,
        env={"TG_API_ID": "12345", "TG_API_HASH": "hash_abc", "TG_BOT_TOKEN": "123:TOKEN"},
    )
    assert cfg.tg_api_id == 12345

    # 2. When env vars lack credentials, raises actionable PermissionError mentioning chmod/10001
    with pytest.raises(PermissionError, match="10001|chmod"):
        load_config(toml_path=locked_toml, dotenv_path=None, env={})


@pytest.mark.asyncio
async def test_important1_cmd_vnc_refuses_token_leak_in_group_chat(tmp_path: Path) -> None:
    store = Store(tmp_path / "vnc.db")
    store.owner = 777
    sent_messages: list[tuple[int, str]] = []

    class _FakeBot:
        async def send_message(self, chat_id: int, text: str, **_kw: Any) -> Any:
            sent_messages.append((chat_id, text))
            return SimpleNamespace(id=len(sent_messages))

    class _FakeWechat:
        async def status(self) -> dict[str, Any]:
            return {"vnc_listen": "127.0.0.1:6080", "novnc_token": "super_secret_novnc_tok"}

    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", data_dir=tmp_path)
    core = BridgeCore(cfg, store, wechat=_FakeWechat(), bot=_FakeBot())  # type: ignore[arg-type]
    router = CommandRouter(core)

    try:
        await router._cmd_vnc(chat_id=-100999888, topic_id=0, is_private=False)
        assert len(sent_messages) == 1
        assert "super_secret_novnc_tok" not in sent_messages[0][1]

        await router._cmd_vnc(chat_id=777, topic_id=0, is_private=True)
        assert len(sent_messages) == 2
        assert "super_secret_novnc_tok" in sent_messages[1][1]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_important2_tun2socks_missing_sysctl_falls_back_to_ipv6_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[tuple[str, ...]] = []

    class _FakeProc:
        def __init__(self, rc: int = 0, out: bytes = b"") -> None:
            self.returncode = rc
            self.stderr = None
            self._out = out

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._out, b""

        async def wait(self) -> int:
            return self.returncode

        def terminate(self) -> None:
            pass

    async def _fake_exec(*cmd: str, **_kwargs: Any) -> _FakeProc:
        executed.append(tuple(cmd))
        if cmd[:5] == ("ip", "-4", "route", "show", "default"):
            return _FakeProc(0, b"default via 172.18.0.1 dev eth0\n")
        if cmd[0] == "sysctl":
            raise FileNotFoundError(2, "No such file or directory: 'sysctl'")
        return _FakeProc(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    mgr = Tun2SocksManager("socks5://93.184.216.34:1080", config_path=tmp_path / "tun.yaml")
    await mgr.start()
    assert ("ip", "-6", "route", "replace", "unreachable", "default", "metric", "100") in executed
    assert mgr._ipv6_route_installed is True


@pytest.mark.asyncio
async def test_important3_partial_mounts_client_not_treated_as_mock() -> None:
    partial_client = httpx.AsyncClient(
        mounts={"https://only-mock.test": httpx.MockTransport(lambda req: httpx.Response(200, text="ok"))},
        trust_env=False,
    )
    try:
        assert net_mod._is_mock_http_client(partial_client) is False
        res = await net_mod.stream_public_http(
            "http://127.0.0.1:65500/secret",
            http_client=partial_client,
            max_bytes=1024,
        )
        assert res is None
    finally:
        await partial_client.aclose()


@pytest.mark.asyncio
async def test_important4_fetch_public_bytes_preserves_distinct_hostnames_across_same_vip_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        h = host.decode("ascii", "ignore") if isinstance(host, bytes) else str(host)
        if h in {"cdn-a.example.com", "cdn-b.example.com"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]
        raise socket.gaierror("unexpected host")

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    seen_url_hosts: list[str] = []

    async def _fake_handle_async_request(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        assert isinstance(self._pool._network_backend, net_mod.PublicIPPinningBackend)
        seen_url_hosts.append(request.url.host)
        if request.url.host == "cdn-a.example.com":
            return httpx.Response(302, headers={"location": "https://cdn-b.example.com/final"})
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>ok</html>")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _fake_handle_async_request)

    body, ct, final_url = await net_mod._fetch_public_bytes("https://cdn-a.example.com/start", max_bytes=4096)
    assert body == b"<html>ok</html>"
    assert ct == "text/html"
    assert final_url == "https://cdn-b.example.com/final"
    assert seen_url_hosts == ["cdn-a.example.com", "cdn-b.example.com"]


@pytest.mark.asyncio
async def test_important5_send_media_caption_timeout_preserves_confirmed_media_result(tmp_path: Path) -> None:
    img_path = tmp_path / "photo.jpg"
    img_path.write_bytes(b"\xff\xd8\xff\xe0testjpeg")

    chat_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(
                        role="panel",
                        name="聊天面板",
                        bounds=(310, 0, 970, 800),
                        children=[
                            AtspiNode(role="label", name="Alice", bounds=(340, 16, 300, 32)),
                            AtspiNode(
                                role="text",
                                name="输入",
                                states=frozenset({"editable", "visible", "showing"}),
                                bounds=(330, 660, 900, 100),
                            ),
                            AtspiNode(role="push button", name="发送(S)", bounds=(1140, 760, 90, 30)),
                        ],
                    )
                ],
            )
        ],
    )

    calls = 0

    async def _wait_for_outbound(tid: str, before_lid: int, timeout: float = 5.0) -> dict[str, Any] | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"local_id": before_lid + 1, "svr_id": "501", "msg_uid": f"{tid}:{before_lid + 1}"}
        await asyncio.sleep(0.5)
        return None

    x11 = SimpleNamespace(
        set_clipboard_files=lambda _p: asyncio.sleep(0),
        set_clipboard_text=lambda _t: asyncio.sleep(0),
        set_clipboard_png=lambda _b: asyncio.sleep(0),
        clear_clipboard=lambda: asyncio.sleep(0),
        hotkey=lambda *_k: asyncio.sleep(0),
        key_press=lambda _k: asyncio.sleep(0),
        type_text=lambda _t: asyncio.sleep(0),
        click=lambda *_a, **_kw: asyncio.sleep(0),
        capture_screen_png=lambda: asyncio.sleep(0, result=b""),
    )
    watcher = SimpleNamespace(
        resolve_contact_target=lambda tid: {
            "thread_id": tid,
            "expected_titles": ["Alice"],
            "search_term": "Alice",
            "is_group": False,
        },
        get_max_local_id=lambda _tid: 1,
        wait_for_outbound_message=_wait_for_outbound,
    )
    ui = UIQueue(
        atspi=SimpleNamespace(get_wechat_root=lambda: chat_tree, click_node=lambda _n: True),  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        send_timeout_s=0.12,
    )

    res = await ui.send_media("wxid_alice", "image", img_path, caption="补充说明")
    assert res["ok"] is True
    assert res["local_id"] == 2
    assert res["caption_status"] == "unconfirmed"
    assert res["caption_result"] is None


@pytest.mark.asyncio
async def test_important6_serialized_ui_op_double_cancel_during_scrub_clears_active_op_started_at() -> None:
    scrub_entered = asyncio.Event()

    async def _slow_clear() -> None:
        scrub_entered.set()
        await asyncio.sleep(5.0)

    x11 = SimpleNamespace(
        clear_clipboard=_slow_clear,
        set_clipboard_text=lambda _t: asyncio.sleep(0),
    )
    ui = UIQueue(
        atspi=SimpleNamespace(get_wechat_root=lambda: None),  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.01,
    )

    async def _run_op() -> bytes:
        ui._clipboard_pasted_at = asyncio.get_running_loop().time()
        await asyncio.sleep(5.0)
        return b""

    # Invoke through real @serialized_ui_op wrapper (`capture_screen`)
    orig_capture = getattr(x11, "capture_screen_png", None)

    async def _hanging_capture() -> bytes:
        ui._clipboard_pasted_at = 1.0
        await asyncio.sleep(5.0)
        return b""

    x11.capture_screen_png = _hanging_capture
    task = asyncio.create_task(ui.capture_screen())
    await asyncio.sleep(0.03)
    task.cancel()
    await scrub_entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _ = orig_capture
    assert ui._active_op_started_at is None
    assert ui._lock.locked() is False
    assert ui.is_wedged() is False


def test_important7_mention_popup_top_level_window_and_unrelated_menu_guard() -> None:
    top_win_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(role="frame", name="微信", bounds=(0, 0, 1280, 800)),
            AtspiNode(
                role="window",
                name="",
                bounds=(410, 480, 220, 180),
                children=[AtspiNode(role="list item", name="鲍勃", bounds=(415, 485, 200, 28))],
            ),
        ],
    )
    assert _has_open_mention_popup(top_win_tree) is True

    unrelated_ctx_menu = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="menu",
                name="",
                bounds=(500, 300, 120, 96),
                children=[
                    AtspiNode(role="menu item", name="复制", bounds=(505, 305, 110, 28)),
                    AtspiNode(role="menu item", name="撤回", bounds=(505, 335, 110, 28)),
                ],
            )
        ],
    )
    assert _has_open_mention_popup(unrelated_ctx_menu) is False

    unrelated_panel = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="panel",
                name="选择文件",
                bounds=(300, 200, 400, 300),
                children=[AtspiNode(role="list item", name="report.pdf", bounds=(310, 220, 200, 28))],
            )
        ],
    )
    assert _has_open_mention_popup(unrelated_panel) is False


@pytest.mark.asyncio
async def test_important8_group_mention_grapheme_zwj_emoji_fallback_never_eats_at_or_prefix() -> None:
    def _delete_one_grapheme(buf: str) -> str:
        if not buf:
            return buf
        # Minimal ZWJ / modifier aware grapheme backspace matching Qt QTextCursor::deletePreviousChar
        idx = len(buf) - 1
        if ord(buf[idx]) in range(0xFE00, 0xFE10) or ord(buf[idx]) in range(0x1F3FB, 0x1F400):
            idx = max(0, idx - 1)
        while idx > 0 and buf[idx - 1] == "\u200d":
            idx = max(0, idx - 2)
        return buf[:idx]

    class _GraphemeX11:
        def __init__(self) -> None:
            self.clipboard = ""
            self.composer = ""

        async def set_clipboard_text(self, text: str) -> None:
            self.clipboard = text

        async def clear_clipboard(self) -> None:
            self.clipboard = ""

        async def hotkey(self, *keys: str) -> None:
            if keys == ("ctrl", "v"):
                self.composer += self.clipboard

        async def key_press(self, key: str) -> None:
            if key == "BackSpace":
                self.composer = _delete_one_grapheme(self.composer)

        async def type_text(self, text: str) -> None:
            self.composer += text

        async def click(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def capture_screen_png(self) -> bytes:
            return b""

    popup_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(
                        role="panel",
                        name="聊天面板",
                        bounds=(310, 0, 970, 800),
                        children=[
                            AtspiNode(role="label", name="项目群 (8)", bounds=(340, 16, 300, 32)),
                            AtspiNode(
                                role="text",
                                name="输入",
                                states=frozenset({"editable", "visible", "showing"}),
                                bounds=(330, 660, 900, 100),
                            ),
                            AtspiNode(role="push button", name="发送(S)", bounds=(1140, 760, 90, 30)),
                        ],
                    ),
                    AtspiNode(
                        role="popup menu",
                        name="@提醒",
                        bounds=(350, 420, 220, 160),
                        children=[AtspiNode(role="menu item", name="李四", bounds=(355, 425, 200, 28))],
                    ),
                ],
            )
        ],
    )

    x11 = _GraphemeX11()
    ui = UIQueue(
        atspi=SimpleNamespace(get_wechat_root=lambda: popup_tree, click_node=lambda _n: True),  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=SimpleNamespace(
            resolve_contact_target=lambda tid: {
                "thread_id": tid,
                "expected_titles": ["项目群"],
                "search_term": "项目群",
                "is_group": True,
            },
            get_max_local_id=lambda _tid: 1,
            wait_for_outbound_message=lambda tid, bid, timeout=5.0: asyncio.sleep(
                0, result={"local_id": bid + 1, "svr_id": "88", "msg_uid": f"{tid}:{bid + 1}"}
            ),
        ),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )

    await ui.send_text(
        "room@chatroom",
        "请 @张三 看下",
        mentions=[{"wxid": "wxid_zs", "display_name": "张总👨‍💻", "matched_token": "张三"}],
    )
    assert x11.composer == "请 @张三 看下"


@pytest.mark.asyncio
async def test_important9_client_auth_login_auth_screen_and_fetch_media_timeouts_exceed_queue_wait() -> None:
    seen_timeouts: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts[request.url.path] = request.extensions.get("timeout")
        if request.url.path == "/v1/auth/screen":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n")
        return httpx.Response(200, json={"ok": True})

    client = WeChatdClient(
        base_url="http://wechatd",
        token="tok",
        transport=httpx.MockTransport(_handler),
    )
    try:
        await client.auth_login()
        await client.auth_screen()
        await client.fetch_media("wxid_a:1", thread_id="wxid_a", timeout=120.0)

        for path, min_expected in (
            ("/v1/auth/login", 195.0),
            ("/v1/auth/screen", 195.0),
            ("/v1/media/wxid_a:1/fetch", 285.0),
        ):
            ext = seen_timeouts[path]
            assert isinstance(ext, dict)
            assert float(ext["read"]) >= min_expected, f"{path} read timeout {ext['read']} < {min_expected}"
    finally:
        await client.close()
