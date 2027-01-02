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
