"""Lightweight built-in aiohttp noVNC static asset & WebSocket-to-VNC TCP proxy.

Replaces the standalone `websockify` Python interpreter process (saving ~30-45 MiB RSS
and preventing forked worker leaks) while remaining 100% compatible with noVNC v1.5.0.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import mimetypes
import secrets
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

logger = logging.getLogger(__name__)

_TCP_CHUNK_BYTES = 65536
_NOVNC_COOKIE_NAME = "wx_novnc"
_NOVNC_CLEAN_REDIRECT = "/vnc.html?autoconnect=1&resize=scale"


class NoVncServer:
    """Serves `/usr/share/novnc` static files and proxies `/websockify` binary WS frames to Xtigervnc."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 6080,
        vnc_host: str = "127.0.0.1",
        vnc_port: int = 5901,
        web_dir: str | Path = "/usr/share/novnc",
        heartbeat_sec: float = 30.0,
        auth_token: str | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.vnc_host = vnc_host
        self.vnc_port = int(vnc_port)
        self.web_dir = Path(web_dir).resolve()
        self.heartbeat_sec = max(5.0, float(heartbeat_sec))
        self.auth_token: str = (auth_token or "").strip() or secrets.token_urlsafe(24)

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._active_ws: set[web.WebSocketResponse] = set()
        self.bound_port: int | None = None

    @property
    def is_running(self) -> bool:
        return self._runner is not None and self._site is not None

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/websockify", self._handle_ws)
        app.router.add_get("/", self._handle_root)
        app.router.add_get("/{tail:.+}", self._handle_static)
        return app

    @staticmethod
    def _is_ws_upgrade(request: web.Request) -> bool:
        return (request.headers.get("Upgrade") or "").strip().lower() == "websocket"

    def _check_auth(self, request: web.Request) -> tuple[bool, bool]:
        """Return `(is_authenticated, used_query_token)`."""
        q_tok = (request.query.get("token") or "").strip()
        if q_tok:
            return hmac.compare_digest(q_tok, self.auth_token), True
        c_tok = (request.cookies.get(_NOVNC_COOKIE_NAME) or "").strip()
        if c_tok:
            return hmac.compare_digest(c_tok, self.auth_token), False
        return False, False

    @staticmethod
    def _unauthorized_response(message: str = "Unauthorized: run /vnc in Telegram for access URL") -> web.Response:
        return web.Response(status=401, text=message, headers={"Cache-Control": "no-store"})

    def _cookie_bootstrap_redirect(self) -> web.Response:
        resp = web.Response(
            status=302,
            headers={
                "Location": _NOVNC_CLEAN_REDIRECT,
                "Cache-Control": "no-store",
            },
        )
        resp.set_cookie(
            _NOVNC_COOKIE_NAME,
            self.auth_token,
            httponly=True,
            samesite="Strict",
            path="/",
        )
        return resp

    @staticmethod
    def _is_same_origin(request: web.Request) -> bool:
        origin_raw = (request.headers.get("Origin") or "").strip()
        if not origin_raw or origin_raw.lower() == "null":
            return False
        try:
            o_parts = urlsplit(origin_raw)
            o_port = o_parts.port
        except ValueError:
            return False
        o_scheme = o_parts.scheme.lower()
        if (
            o_scheme not in ("http", "https")
            or not o_parts.hostname
            or o_parts.path not in ("", "/")
            or o_parts.query
            or o_parts.fragment
            or o_parts.username is not None
            or o_parts.password is not None
        ):
            return False
        if not request.secure and o_scheme != "http":
            return False
        eff_o_port = o_port or (443 if o_scheme == "https" else 80)

        host_hdr = (request.headers.get("Host") or "").strip()
        if not host_hdr:
            return False
        try:
            h_parts = urlsplit(f"//{host_hdr}")
            h_port = h_parts.port
        except ValueError:
            return False
        if not h_parts.hostname or h_parts.path or h_parts.query or h_parts.fragment:
            return False
        req_scheme = "https" if request.secure else "http"
        eff_h_port = h_port or (443 if req_scheme == "https" else 80)
        return o_parts.hostname.lower() == h_parts.hostname.lower() and eff_o_port == eff_h_port

    async def _handle_root(self, request: web.Request) -> web.StreamResponse:
        if self._is_ws_upgrade(request):
            return await self._handle_ws(request)
        ok, from_query = self._check_auth(request)
        if not ok:
            return self._unauthorized_response()
        if from_query:
            return self._cookie_bootstrap_redirect()
        if (self.web_dir / "vnc.html").is_file():
            raise web.HTTPFound("/vnc.html")
        if (self.web_dir / "index.html").is_file():
            return web.FileResponse(self.web_dir / "index.html", headers={"Cache-Control": "no-store"})
        return web.Response(status=404, text="noVNC assets not found")

    async def _handle_static(self, request: web.Request) -> web.StreamResponse:
        if self._is_ws_upgrade(request):
            return await self._handle_ws(request)
        ok, from_query = self._check_auth(request)
        if not ok:
            return self._unauthorized_response()
        rel_raw = request.match_info.get("tail", "").lstrip("/")
        if not rel_raw or "\x00" in rel_raw:
            return web.Response(status=400, text="Invalid path")
        # Reject explicit path traversal segments before resolution
        parts = rel_raw.replace("\\", "/").split("/")
        if any(seg in ("", "..") for seg in parts):
            return web.Response(status=403, text="Forbidden")
        if rel_raw == "vnc.html" and from_query:
            return self._cookie_bootstrap_redirect()
        try:
            target = (self.web_dir / rel_raw).resolve()
        except OSError:
            return web.Response(status=404, text="Not found")
        if not target.is_relative_to(self.web_dir) or not target.is_file():
            return web.Response(status=404, text="Not found")
        ctype, _ = mimetypes.guess_type(target.name)
        headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}
        if rel_raw == "vnc.html":
            headers["Cache-Control"] = "no-store"
        if ctype:
            headers["Content-Type"] = ctype
        return web.FileResponse(target, headers=headers)

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        ok, from_query = self._check_auth(request)
        if not ok:
            return self._unauthorized_response("Unauthorized noVNC WebSocket")
        if "Origin" in request.headers:
            if not self._is_same_origin(request):
                return web.Response(
                    status=403,
                    text="Forbidden: cross-origin noVNC WebSocket rejected",
                    headers={"Cache-Control": "no-store"},
                )
        elif not from_query:
            return web.Response(
                status=403,
                text="Forbidden: Origin header required for cookie-authenticated WebSocket",
                headers={"Cache-Control": "no-store"},
            )

        ws = web.WebSocketResponse(
            protocols=("binary",),
            heartbeat=self.heartbeat_sec,
            max_msg_size=16 * 1024 * 1024,
        )
        await ws.prepare(request)
        self._active_ws.add(ws)

        writer: asyncio.StreamWriter | None = None
        try:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.vnc_host, self.vnc_port),
                    timeout=5.0,
                )
            except Exception as exc:
                logger.warning("noVNC failed connecting to VNC %s:%d: %s", self.vnc_host, self.vnc_port, exc)
                await ws.close(code=1011, message=b"VNC upstream unreachable")
                return ws

            sock = writer.get_extra_info("socket")
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            async def _ws_to_tcp() -> None:
                assert writer is not None
                async for msg in ws:
                    if msg.type == WSMsgType.BINARY:
                        writer.write(msg.data)
                        await writer.drain()
                    elif msg.type == WSMsgType.TEXT:
                        writer.write(msg.data.encode("utf-8"))
                        await writer.drain()
                    elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                        break

            async def _tcp_to_ws() -> None:
                while True:
                    chunk = await reader.read(_TCP_CHUNK_BYTES)
                    if not chunk:
                        break
                    await ws.send_bytes(chunk)

            t_in = asyncio.create_task(_ws_to_tcp(), name="novnc-ws-to-tcp")
            t_out = asyncio.create_task(_tcp_to_ws(), name="novnc-tcp-to-ws")
            done, pending = await asyncio.wait({t_in, t_out}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in (*done, *pending):
                with contextlib.suppress(asyncio.CancelledError, ConnectionError, OSError, Exception):
                    await task
        finally:
            self._active_ws.discard(ws)
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            if not ws.closed:
                with contextlib.suppress(Exception):
                    await ws.close()
        return ws

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = self._build_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, host=self.host, port=self.port, reuse_address=True)
        try:
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner
        self._site = site
        sockets: list[Any] = list(getattr(getattr(site, "_server", None), "sockets", ()) or ())
        self.bound_port = int(sockets[0].getsockname()[1]) if sockets else self.port
        logger.info(
            "Started built-in noVNC server on %s:%d -> %s:%d (web=%s)",
            self.host,
            self.bound_port,
            self.vnc_host,
            self.vnc_port,
            self.web_dir,
        )

    async def stop(self) -> None:
        for ws in list(self._active_ws):
            with contextlib.suppress(Exception):
                await ws.close()
        self._active_ws.clear()
        runner, self._runner, self._site, self.bound_port = self._runner, None, None, None
        if runner is not None:
            with contextlib.suppress(Exception):
                await runner.cleanup()
