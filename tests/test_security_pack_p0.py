"""P0 Security regression tests (Spec 1.1 noVNC CSWSH/Auth, 1.2 SSRF IP pinning, 1.4/1.5 WebView & callbacks)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import aiohttp
import pytest


@pytest.mark.asyncio
async def test_novnc_requires_token_and_blocks_cswsh_cross_origin(tmp_path: Path) -> None:
    from wechat_box.novnc import NoVncServer

    web_dir = tmp_path / "novnc"
    web_dir.mkdir()
    (web_dir / "vnc.html").write_text("<html><body>noVNC Protected</body></html>", encoding="utf-8")
    (web_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")

    async def _vnc_echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            writer.write(b"RFB 003.008\n")
            await writer.drain()
            data = await reader.read(1024)
            if data:
                writer.write(b"ACK:" + data)
                await writer.drain()
        finally:
            writer.close()

    tcp_server = await asyncio.start_server(_vnc_echo, "127.0.0.1", 0)
    vnc_port = tcp_server.sockets[0].getsockname()[1]

    novnc = NoVncServer(
        host="127.0.0.1",
        port=0,
        vnc_host="127.0.0.1",
        vnc_port=vnc_port,
        web_dir=web_dir,
    )
    assert isinstance(novnc.auth_token, str) and len(novnc.auth_token) >= 24
    tok = novnc.auth_token

    await novnc.start()
    try:
        port = novnc.bound_port
        base_url = f"http://127.0.0.1:{port}"

        # 1. Unauthenticated HTTP & WS requests must be rejected with 401
        async with aiohttp.ClientSession() as anon:
            for path in ("/", "/vnc.html", "/app.js"):
                async with anon.get(f"{base_url}{path}", allow_redirects=False) as resp:
                    assert resp.status == 401, f"Expected 401 on unauthenticated {path}, got {resp.status}"
            async with anon.get(f"{base_url}/?token=wrong-token", allow_redirects=False) as resp:
                assert resp.status == 401

            with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                await anon.ws_connect(
                    f"{base_url}/websockify",
                    headers={"Origin": base_url},
                    protocols=("binary",),
                )
            assert exc_info.value.status == 401

        # 2. Valid `?token=` sets HttpOnly SameSite=Strict cookie & 302 redirects to clean URL
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as authed:
            async with authed.get(f"{base_url}/?token={tok}", allow_redirects=False) as resp:
                assert resp.status == 302
                loc = resp.headers.get("Location", "")
                assert loc == "/vnc.html?autoconnect=1&resize=scale"
                assert tok not in loc
                set_cookie = resp.headers.get("Set-Cookie", "")
                assert "wx_novnc=" in set_cookie
                assert "HttpOnly" in set_cookie
                assert "SameSite=Strict" in set_cookie
                assert resp.headers.get("Cache-Control") == "no-store"

            # Follow into /vnc.html & static JS using cookie
            async with authed.get(f"{base_url}/vnc.html") as resp:
                assert resp.status == 200
                assert "noVNC Protected" in await resp.text()
            async with authed.get(f"{base_url}/app.js") as resp:
                assert resp.status == 200

            # 3. CSWSH defense: valid cookie + cross-site Origin MUST be rejected with 403
            for bad_origin in (
                "https://evil.example",
                "http://evil.example:6080",
                f"http://localhost:{port}",  # mismatched host vs 127.0.0.1 Host header
                "null",
            ):
                with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                    await authed.ws_connect(
                        f"{base_url}/websockify",
                        headers={"Origin": bad_origin},
                        protocols=("binary",),
                    )
                assert exc_info.value.status == 403, f"Expected 403 for Origin={bad_origin!r}"

            # 4. Cookie-only WS without Origin header must also be rejected with 403
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                await authed.ws_connect(f"{base_url}/websockify", protocols=("binary",))
            assert exc_info.value.status == 403

            # 5. Legitimate browser WS: valid cookie + matching same-host Origin succeeds
            async with authed.ws_connect(
                f"{base_url}/websockify",
                headers={"Origin": base_url},
                protocols=("binary",),
            ) as ws:
                greeting = await ws.receive_bytes()
                assert greeting == b"RFB 003.008\n"
                await ws.send_bytes(b"ping")
                assert await ws.receive_bytes() == b"ACK:ping"

        # 6. Explicit `?token=` query without Origin (CLI diagnostic client) succeeds,
        #    but explicit `?token=` WITH cross-site Origin is still blocked (403).
        async with aiohttp.ClientSession() as cli:
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                await cli.ws_connect(
                    f"{base_url}/websockify?token={tok}",
                    headers={"Origin": "https://attacker.invalid"},
                    protocols=("binary",),
                )
            assert exc_info.value.status == 403

            async with cli.ws_connect(
                f"{base_url}/websockify?token={tok}",
                protocols=("binary",),
            ) as ws:
                assert await ws.receive_bytes() == b"RFB 003.008\n"
    finally:
        await novnc.stop()
        tcp_server.close()
        await tcp_server.wait_closed()


@pytest.mark.asyncio
async def test_novnc_token_plumbing_status_and_tg_vnc_command(tmp_path: Path) -> None:
    from tg_bridge.commands import CommandRouter
    from wechat_box.config import load_daemon_config
    from wechat_box.process import ProcessSupervisor, SupervisorConfig
    from wechat_box.server import WeChatdServer

    cfg = load_daemon_config(env={"NOVNC_TOKEN": "custom-novnc-secret-token"})
    assert cfg.novnc_token == "custom-novnc-secret-token"

    sup = ProcessSupervisor(SupervisorConfig(novnc_port=6080))
    assert isinstance(sup.novnc_token, str) and len(sup.novnc_token) >= 24

    class _DummyQueue:
        queue_depth = 0

        def is_wedged(self) -> bool:
            return False

    srv = WeChatdServer(
        token="bearer-secret",
        watcher=None,
        ui_queue=_DummyQueue(),  # type: ignore[arg-type]
        atspi=None,  # type: ignore[arg-type]
        supervisor=sup,
        sock_path=None,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
        token_file=tmp_path / "token",
    )
    payload = srv._build_status_payload(None, False)
    assert payload["novnc_token"] == sup.novnc_token

    # Verify Telegram /vnc includes `?token=<novnc_token>`
    sent_messages: list[str] = []

    class _FakeBot:
        async def send_message(self, chat_id: int, text: str, **kw: Any) -> Any:
            sent_messages.append(text)
            return type("Msg", (), {"id": 1})()

    class _FakeWechat:
        async def status(self) -> dict[str, Any]:
            return {"vnc_listen": "127.0.0.1:6080", "novnc_token": sup.novnc_token}

    class _FakeStore:
        owner = 1001

    class _FakePairing:
        active = False

    class _FakeConfig:
        novnc_port = 6080

    class _FakeCore:
        bot = _FakeBot()
        wechat = _FakeWechat()
        store = _FakeStore()
        pairing = _FakePairing()
        config = _FakeConfig()

    router = CommandRouter(_FakeCore())  # type: ignore[arg-type]
    out = await router.handle_command(text="/vnc", chat_id=1001, sender_id=1001, is_private=True)
    assert f"http://127.0.0.1:6080/?token={sup.novnc_token}" in (out or "")


@pytest.mark.asyncio
async def test_ssrf_shared_real_http_client_blocks_private_dns_and_local_listener(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket as std_socket

    import httpx

    from tg_bridge.config import BridgeConfig
    from tg_bridge.core import BridgeCore
    from tg_bridge.store import Store
    from tg_bridge.webapp.net import stream_public_http

    # Spin up a real local HTTP server on 127.0.0.1 to prove zero connections reach it via DNS SSRF
    local_hits = 0

    async def _internal_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal local_hits
        local_hits += 1
        try:
            await reader.read(1024)
            body = b"<html><title>INTERNAL_SECRET_TITLE</title></html>"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()

    srv = await asyncio.start_server(_internal_http, "127.0.0.1", 0)
    local_port = srv.sockets[0].getsockname()[1]

    orig_sock_getaddrinfo = std_socket.getaddrinfo

    def _fake_sock_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        raw_h = host.decode("ascii", "ignore") if isinstance(host, (bytes, bytearray)) else str(host)
        h = raw_h.lower().rstrip(".")
        p = int(port or 80)
        if h == "evil-local.example.com":
            return [(std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))]
        if h == "evil-meta.example.com":
            return [(std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("169.254.169.254", p))]
        if h == "evil-cgnat.example.com":
            return [(std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("100.100.100.200", p))]
        if h == "dual-record.example.com":
            return [
                (std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("93.184.216.34", p)),
                (std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)),
            ]
        return orig_sock_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(std_socket, "getaddrinfo", _fake_sock_getaddrinfo)

    import urllib.request

    for env_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})

    store = Store(tmp_path / "ssrf.db")
    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="123:ABC", data_dir=tmp_path)
    core = BridgeCore(cfg, store, wechat=None, bot=None)  # type: ignore[arg-type]
    shared_client = core._get_http_client()
    raw_unhardened_client = httpx.AsyncClient(follow_redirects=False, timeout=1.5, trust_env=False)

    try:
        for domain in (
            "evil-local.example.com",
            "evil-meta.example.com",
            "evil-cgnat.example.com",
            "dual-record.example.com",
        ):
            got = await stream_public_http(
                f"http://{domain}:{local_port}/secret",
                http_client=shared_client,
                max_bytes=65536,
                timeout=2.0,
            )
            assert got is None, f"SSRF not blocked for {domain} with shared _get_http_client()"

        # Even if a caller passes a plain unhardened httpx.AsyncClient, stream_public_http must block it
        got_raw = await stream_public_http(
            f"http://evil-local.example.com:{local_port}/secret",
            http_client=raw_unhardened_client,
            max_bytes=65536,
            timeout=2.0,
        )
        assert got_raw is None
        assert local_hits == 0, f"Local internal HTTP listener was hit {local_hits} time(s)!"
    finally:
        await raw_unhardened_client.aclose()
        if core._shared_http_client is not None:
            await core._shared_http_client.aclose()
        store.close()
        srv.close()
        await srv.wait_closed()


@pytest.mark.asyncio
async def test_ssrf_pinning_backend_dials_literal_public_ip_and_blocks_dial_time_rebind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket as std_socket

    import httpcore

    from tg_bridge.webapp.net import PublicIPPinningBackend

    dialed: list[tuple[str, int]] = []

    class _RecordingBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> Any:
            dialed.append((host, port))
            raise httpcore.ConnectError("synthetic stop after recording dial target")

        async def connect_unix_socket(
            self,
            path: str,
            timeout: float | None = None,
            socket_options: Any = None,
        ) -> Any:
            raise AssertionError("unix socket must not be called")

        async def sleep(self, seconds: float) -> None:
            return None

    loop = asyncio.get_running_loop()

    async def _fake_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        h = str(host).lower().rstrip(".")
        p = int(port or 443)
        if h in ("wx.qlogo.cn", "mmbiz.qpic.cn"):
            return [(std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]
        if h == "rebind.example.com":
            return [(std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))]
        raise std_socket.gaierror("nxdomain")

    monkeypatch.setattr(loop, "getaddrinfo", _fake_getaddrinfo)

    backend = PublicIPPinningBackend(_RecordingBackend())

    # Public domains resolve and dial the validated literal IP (preventing OS-level second lookup)
    with pytest.raises(httpcore.ConnectError, match="synthetic stop"):
        await backend.connect_tcp("wx.qlogo.cn", 443)
    assert dialed == [("93.184.216.34", 443)]

    # Rebound private IP at dial time is blocked BEFORE inner.connect_tcp is ever called
    dialed.clear()
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("rebind.example.com", 443)
    assert dialed == []

    # Unix socket dial is unconditionally refused
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_unix_socket("/run/wxbridge/wechatd.sock")


@pytest.mark.asyncio
async def test_revoke_web_rotates_miniapp_and_optional_history_salts_with_zero_breakage_upgrade(
    tmp_path: Path,
) -> None:
    from urllib.parse import parse_qs, urlsplit

    from telethon.tl import types

    from tg_bridge.commands import CommandRouter
    from tg_bridge.config import BridgeConfig
    from tg_bridge.core import BridgeCore
    from tg_bridge.history_web import make_history_sig
    from tg_bridge.store import Store
    from tg_bridge.webapp.auth import make_contact_sig, make_directory_sig, make_moments_sig

    bot_token = "999888:TEST_REVOKE_WEB_SECRET_TOKEN"
    store = Store(tmp_path / "revoke.db")
    store.owner = 777

    sent_markups: list[Any] = []

    class _FakeBot:
        async def send_message(self, chat_id: int, text: str, **kw: Any) -> Any:
            if "buttons" in kw and kw["buttons"] is not None:
                sent_markups.append(kw["buttons"])
            return type("Msg", (), {"id": 10})()

    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="h",
        tg_bot_token=bot_token,
        data_dir=tmp_path,
        web_app_url="https://bridge.example.com",
    )
    core = BridgeCore(cfg, store, wechat=None, bot=_FakeBot())  # type: ignore[arg-type]
    router = CommandRouter(core)

    import json as std_json

    hid = store.history_id(
        wx_msg="m_hist_1",
        wx_thread="room@chatroom",
        wx_server="svr_1",
        source_json=std_json.dumps({"title": "群聊的聊天记录", "items": [{"sender": "A", "type": "text", "content": "hi"}]}),
    )

    try:
        # 1. Zero-breakage upgrade: empty salts accept pre-existing unsalted signatures
        assert store.get_webview_sig_salt() == ""
        assert store.get_history_sig_salt() == ""

        legacy_m_sig = make_moments_sig("feed", bot_token, expires_in=None)
        legacy_d_sig = make_directory_sig("main", bot_token, expires_in=None)
        c_eid = core.reader.contacts.make_entry_id("wxid_friend")
        legacy_c_sig = make_contact_sig(c_eid, bot_token)
        legacy_h_sig = make_history_sig(hid, bot_token)

        assert core.reader.moments.authorize("feed", sig=legacy_m_sig) == ""
        assert core.reader.directory._authorize("main", sig=legacy_d_sig) == ""
        assert core.reader.contacts._authorize(c_eid, sig=legacy_c_sig) == ""
        rec, h_err = core.reader.history._authorize(hid, sig=legacy_h_sig)
        assert rec is not None and h_err == ""

        old_m_ticket = core.reader.moments._stable_ticket("feed")
        old_h_ticket = core.reader.history._stable_ticket(hid)
        assert core.reader.moments.authorize("feed", ticket=old_m_ticket) == ""
        rec_t, _ = core.reader.history._authorize(hid, ticket=old_h_ticket)
        assert rec_t is not None

        # 2. `/revoke_web` rotates Mini App salt, invalidates legacy Mini App sigs & tickets,
        #    re-pushes fresh Reply Keyboard, while keeping historical `/history/{hid}` button working
        reply = await router.handle_command(text="/revoke_web", chat_id=777, sender_id=777, is_private=True)
        assert reply is not None
        salt1 = store.get_webview_sig_salt()
        assert len(salt1) == 32
        assert store.get_history_sig_salt() == ""

        assert core.reader.moments.authorize("feed", sig=legacy_m_sig) != ""
        assert core.reader.moments.authorize("feed", ticket=old_m_ticket) != ""
        assert core.reader.directory._authorize("main", sig=legacy_d_sig) != ""
        assert core.reader.contacts._authorize(c_eid, sig=legacy_c_sig) != ""

        # Historical chat-history link remains valid after plain `/revoke_web`
        rec_still_ok, _ = core.reader.history._authorize(hid, sig=legacy_h_sig)
        assert rec_still_ok is not None

        # Newly pushed Reply Keyboard carries freshly salted signatures that authorize cleanly
        assert any(isinstance(m, types.ReplyKeyboardMarkup) for m in sent_markups)
        new_urls = core.reader.miniapp_keyboard_urls()
        assert new_urls is not None
        new_m_sig = parse_qs(urlsplit(new_urls[0]).query)["sig"][0]
        new_d_sig = parse_qs(urlsplit(new_urls[1]).query)["sig"][0]
        assert new_m_sig != legacy_m_sig
        assert core.reader.moments.authorize("feed", sig=new_m_sig) == ""
        assert core.reader.directory._authorize("main", sig=new_d_sig) == ""

        # 3. `/revoke_web all` rotates BOTH Mini App salt AND History salt
        await router.handle_command(text="/revoke_web all", chat_id=777, sender_id=777, is_private=True)
        assert store.get_webview_sig_salt() != salt1
        assert len(store.get_history_sig_salt()) == 32

        assert core.reader.moments.authorize("feed", sig=new_m_sig) != ""
        rec_revoked, _ = core.reader.history._authorize(hid, sig=legacy_h_sig)
        assert rec_revoked is None
        rec_t_revoked, _ = core.reader.history._authorize(hid, ticket=old_h_ticket)
        assert rec_t_revoked is None

        fresh_h_url = core.reader.history.history_link(hid, signed=True)
        assert fresh_h_url is not None
        fresh_h_sig = parse_qs(urlsplit(fresh_h_url).query)["sig"][0]
        rec_fresh, _ = core.reader.history._authorize(hid, sig=fresh_h_sig)
        assert rec_fresh is not None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_callbacks_fail_closed_when_owner_uninitialized_or_sender_missing(tmp_path: Path) -> None:
    from tg_bridge.config import BridgeConfig
    from tg_bridge.core import (
        ALBUM_RETRY_CALLBACK_PREFIX,
        FRIEND_REQ_CALLBACK_PREFIX,
        MEDIA_FETCH_CALLBACK_PREFIX,
        PAY_CALLBACK_PREFIX,
        VOICE_STT_CALLBACK_PREFIX,
        BridgeCore,
    )
    from tg_bridge.login import NUMPAD_PREFIX, WX_AUTH_CALLBACK_PREFIX
    from tg_bridge.store import Store

    store = Store(tmp_path / "failclosed.db")
    # Leave `store.owner` as `None` (uninitialized / unpaired edge case)
    assert store.owner is None

    pat_calls = 0

    class _FakeWechat:
        async def pat_message(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal pat_calls
            pat_calls += 1
            return {"ok": True}

    class _FakeBot:
        async def send_message(self, *args: Any, **kwargs: Any) -> Any:
            return type("Msg", (), {"id": 1})()

    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="123:ABC", data_dir=tmp_path)
    core = BridgeCore(cfg, store, wechat=_FakeWechat(), bot=_FakeBot())  # type: ignore[arg-type]

    try:
        for attacker_id in (None, 999999):
            r_stt = await core.handle_voice_stt_callback(
                f"{VOICE_STT_CALLBACK_PREFIX}go",
                sender_id=attacker_id,
                chat_id=-1001,
                msg_id=1,
            )
            assert r_stt["status"] == "forbidden"

            r_pay = await core.handle_pay_callback(
                f"{PAY_CALLBACK_PREFIX}tok1",
                sender_id=attacker_id,
                chat_id=-1001,
                msg_id=1,
            )
            assert r_pay["status"] == "forbidden"

            r_fetch = await core.handle_media_fetch_callback(
                f"{MEDIA_FETCH_CALLBACK_PREFIX}go",
                sender_id=attacker_id,
                chat_id=-1001,
                msg_id=1,
            )
            assert r_fetch["status"] == "forbidden"

            r_fr = await core.handle_friend_request_callback(
                f"{FRIEND_REQ_CALLBACK_PREFIX}ok:tok1",
                sender_id=attacker_id,
                chat_id=100,
                msg_id=1,
            )
            assert r_fr["status"] == "forbidden"

            r_alb = await core.handle_album_retry_callback(
                f"{ALBUM_RETRY_CALLBACK_PREFIX}tok1",
                sender_id=attacker_id,
                chat_id=-1001,
                msg_id=1,
            )
            assert r_alb["status"] == "forbidden"

            r_wxa = await core.wx_login.handle_callback(
                f"{WX_AUTH_CALLBACK_PREFIX}manual",
                sender_id=attacker_id,
                chat_id=100,
                msg_id=1,
            )
            assert r_wxa["status"] == "forbidden"

            txt_tg, btns_tg = await core.tg_login.handle_callback(
                f"{NUMPAD_PREFIX}phone",
                sender_id=attacker_id,
            )
            assert "无权" in txt_tg and btns_tg is None

            r_pat = await core.handle_tg_reaction(
                tg_chat=-1001,
                tg_msg_id=1,
                emoji="👋",
                sender_id=attacker_id,
            )
            assert r_pat["status"] == "forbidden"
            assert pat_calls == 0
    finally:
        store.close()


def test_anonymous_reaction_extract_user_id_rejects_missing_and_channel_peers() -> None:
    from types import SimpleNamespace

    from telethon.tl import types

    from tg_bridge.__main__ import _extract_reaction_user_id

    assert _extract_reaction_user_id(SimpleNamespace(peer_id=None)) is None
    assert _extract_reaction_user_id(SimpleNamespace(peer_id=types.PeerChannel(123456))) is None
    assert _extract_reaction_user_id(SimpleNamespace(peer_id=types.PeerChat(654321))) is None
    assert _extract_reaction_user_id(SimpleNamespace(peer_id=object())) is None
    assert _extract_reaction_user_id(SimpleNamespace(peer_id=types.PeerUser(424242))) == 424242


