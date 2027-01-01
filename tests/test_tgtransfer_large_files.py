"""Regression tests for parallel MTProto big-file upload/download (>10 MiB / 50+ MiB files).

Reproduces the real Telethon same-DC `DcIdInvalidError` bug where calling
`client._borrow_exported_sender(client.session.dc_id)` failed on Telegram servers with
`400 DC_ID_INVALID`, triggering SSE poison-pill `[消息投递降级: file]` on >10 MiB files.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
from telethon import TelegramClient, errors
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession
from telethon.tl import functions, types
from telethon.tl.alltlobjects import LAYER

from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.inbound.dispatcher import SSEDispatcher
from tg_bridge.store import Store
from tg_bridge.tgtransfer import download_file_fast, upload_file_fast


def _make_real_telethon_client(dc_id: int = 5) -> TelegramClient:
    session = MemorySession()
    session.set_dc(dc_id, f"149.154.17{dc_id}.5", 443)
    session.auth_key = AuthKey(bytes([dc_id]) * 256)
    client = TelegramClient(session, 12345, "0123456789abcdef0123456789abcdef")

    async def _guard_borrow(target_dc: int) -> Any:
        if target_dc == dc_id:
            raise errors.DcIdInvalidError(request=functions.auth.ExportAuthorizationRequest(target_dc))
        raise AssertionError(f"Unexpected _borrow_exported_sender({target_dc}) on real TelegramClient")

    client._borrow_exported_sender = _guard_borrow  # type: ignore[method-assign]
    return client


def _make_dc(dc_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=dc_id, ip_address=f"149.154.17{dc_id}.5", port=443)


class _StubMTProtoSender:
    """In-memory stand-in for `telethon.network.mtprotosender.MTProtoSender`."""

    instances: list[_StubMTProtoSender] = []
    uploaded_parts: dict[int, bytes] = {}
    download_payload: bytes = b""
    fail_once_parts: set[int] = set()
    return_cdn_redirect: bool = False
    fail_connect: bool = False
    imported_auth_key: AuthKey = AuthKey(b"\x99" * 256)

    def __init__(self, auth_key: Any, **kwargs: Any) -> None:
        self.initial_auth_key = auth_key
        self.auth_key = auth_key
        self.kwargs = kwargs
        self.connected_to: Any = None
        self.disconnected = False
        self.init_requests: list[Any] = []
        type(self).instances.append(self)

    async def connect(self, connection: Any) -> bool:
        if type(self).fail_connect:
            raise ConnectionError("Simulated parallel socket refusal")
        self.connected_to = connection
        if self.auth_key is None:
            # Emulate DH auth-key negotiation on a foreign DC
            self.auth_key = type(self).imported_auth_key
        return True

    async def disconnect(self) -> None:
        self.disconnected = True

    def send(self, request: Any, ordered: bool = False) -> asyncio.Future[Any]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()

        if isinstance(request, functions.InvokeWithLayerRequest):
            self.init_requests.append(request)
            fut.set_result(SimpleNamespace(ok=True))
            return fut

        if isinstance(request, functions.upload.SaveBigFilePartRequest):
            if request.file_part in type(self).fail_once_parts:
                type(self).fail_once_parts.discard(request.file_part)
                fut.set_exception(errors.ServerError(request=request, message="SERVER_ERROR"))
                return fut
            type(self).uploaded_parts[request.file_part] = request.bytes
            fut.set_result(True)
            return fut

        if isinstance(request, functions.upload.GetFileRequest):
            if type(self).return_cdn_redirect:
                fut.set_result(
                    types.upload.FileCdnRedirect(
                        dc_id=203,
                        file_token=b"tok",
                        encryption_key=b"\x00" * 32,
                        encryption_iv=b"\x00" * 16,
                        file_hashes=[],
                    )
                )
                return fut
            chunk = type(self).download_payload[request.offset : request.offset + request.limit]
            fut.set_result(SimpleNamespace(bytes=chunk))
            return fut

        fut.set_exception(AssertionError(f"Unexpected MTProto request: {request!r}"))
        return fut

    @classmethod
    def reset(cls) -> None:
        cls.instances = []
        cls.uploaded_parts = {}
        cls.download_payload = b""
        cls.fail_once_parts = set()
        cls.return_cdn_redirect = False
        cls.fail_connect = False


async def test_upload_file_fast_same_dc_reuses_auth_key_without_export_authorization(tmp_path: Path) -> None:
    _StubMTProtoSender.reset()
    client = _make_real_telethon_client(dc_id=5)
    orig_init_query = client._init_request.query

    async def _fail_same_dc_export(dc_id: int) -> Any:
        raise errors.DcIdInvalidError(request=functions.auth.ExportAuthorizationRequest(dc_id))

    async def _fake_get_dc(dc_id: int, cdn: bool = False) -> Any:
        return _make_dc(dc_id)

    payload = bytes((i * 37) % 251 for i in range(48 * 1024))
    src = tmp_path / "FlClash-0.9.4-android-arm64.apk.1"
    src.write_bytes(payload)

    client._borrow_exported_sender = _fail_same_dc_export  # type: ignore[method-assign]
    client._get_dc = _fake_get_dc  # type: ignore[method-assign]

    with patch("tg_bridge.tgtransfer.MTProtoSender", _StubMTProtoSender, create=True):
        res = await upload_file_fast(
            client,
            src,
            file_name="FlClash-0.9.4-android-arm64.apk.1",
            workers=4,
            part_size=8192,
            large_threshold=1024,
        )

    assert isinstance(res, types.InputFileBig)
    assert res.parts == 6
    assert res.name == "FlClash-0.9.4-android-arm64.apk.1"
    assert b"".join(_StubMTProtoSender.uploaded_parts[i] for i in range(6)) == payload
    assert len(_StubMTProtoSender.instances) == 4
    for inst in _StubMTProtoSender.instances:
        assert inst.initial_auth_key is client.session.auth_key
        assert inst.disconnected is True
        assert len(inst.init_requests) == 1
        init_layer = inst.init_requests[0]
        assert isinstance(init_layer, functions.InvokeWithLayerRequest)
        assert init_layer.layer == LAYER
        assert isinstance(init_layer.query, functions.InitConnectionRequest)
        assert isinstance(init_layer.query.query, functions.help.GetConfigRequest)
    assert client._init_request.query is orig_init_query


async def test_download_file_fast_same_dc_reuses_auth_key_without_export_authorization(tmp_path: Path) -> None:
    _StubMTProtoSender.reset()
    payload = bytes((i * 19) % 251 for i in range(40 * 1024))
    _StubMTProtoSender.download_payload = payload

    client = _make_real_telethon_client(dc_id=5)

    async def _fail_same_dc_export(dc_id: int) -> Any:
        raise errors.DcIdInvalidError(request=functions.auth.ExportAuthorizationRequest(dc_id))

    async def _fake_get_dc(dc_id: int, cdn: bool = False) -> Any:
        return _make_dc(dc_id)

    client._borrow_exported_sender = _fail_same_dc_export  # type: ignore[method-assign]
    client._get_dc = _fake_get_dc  # type: ignore[method-assign]

    doc = SimpleNamespace(
        id=9001,
        access_hash=8888,
        file_reference=b"\xaa\xbb",
        size=len(payload),
        dc_id=5,
    )
    out_file = tmp_path / "downloaded.apk"

    with patch("tg_bridge.tgtransfer.MTProtoSender", _StubMTProtoSender, create=True):
        res = await download_file_fast(
            client,
            SimpleNamespace(document=doc),
            out_path=out_file,
            workers=4,
            part_size=8192,
            large_threshold=1024,
        )

    assert res == out_file
    assert out_file.read_bytes() == payload
    assert len(_StubMTProtoSender.instances) == 4
    assert all(s.initial_auth_key is client.session.auth_key for s in _StubMTProtoSender.instances)
    assert all(s.disconnected for s in _StubMTProtoSender.instances)


async def test_download_file_fast_cross_dc_exports_auth_once_and_reuses_key(tmp_path: Path) -> None:
    _StubMTProtoSender.reset()
    payload = bytes((i * 13) % 251 for i in range(32 * 1024))
    _StubMTProtoSender.download_payload = payload

    client = _make_real_telethon_client(dc_id=5)
    export_calls: list[int] = []

    async def _fake_call(sender: Any, req: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(req, functions.auth.ExportAuthorizationRequest):
            export_calls.append(req.dc_id)
            return SimpleNamespace(id=77, bytes=b"exported-auth-bytes")
        raise AssertionError(f"Unexpected client call: {req!r}")

    async def _fake_get_dc(dc_id: int, cdn: bool = False) -> Any:
        return _make_dc(dc_id)

    client._call = _fake_call  # type: ignore[method-assign]
    client._get_dc = _fake_get_dc  # type: ignore[method-assign]

    doc = SimpleNamespace(
        id=9002,
        access_hash=9999,
        file_reference=b"\x01\x02",
        size=len(payload),
        dc_id=2,
    )
    out_file = tmp_path / "cross_dc.bin"

    with patch("tg_bridge.tgtransfer.MTProtoSender", _StubMTProtoSender, create=True):
        res = await download_file_fast(
            client,
            SimpleNamespace(document=doc),
            out_path=out_file,
            workers=3,
            part_size=8192,
            large_threshold=1024,
        )

    assert res == out_file
    assert out_file.read_bytes() == payload
    assert export_calls == [2]
    assert len(_StubMTProtoSender.instances) == 3
    first, rest = _StubMTProtoSender.instances[0], _StubMTProtoSender.instances[1:]
    assert first.initial_auth_key is None
    assert isinstance(first.init_requests[0].query.query, functions.auth.ImportAuthorizationRequest)
    for sib in rest:
        assert sib.initial_auth_key is _StubMTProtoSender.imported_auth_key
        assert isinstance(sib.init_requests[0].query.query, functions.help.GetConfigRequest)
    assert all(s.disconnected for s in _StubMTProtoSender.instances)


async def test_upload_file_fast_retries_transient_error_and_falls_back_on_pool_failure(tmp_path: Path) -> None:
    _StubMTProtoSender.reset()
    _StubMTProtoSender.fail_once_parts = {2}
    client = _make_real_telethon_client(dc_id=5)
    payload = b"A" * (32 * 1024)
    src = tmp_path / "retry_test.bin"
    src.write_bytes(payload)

    async def _fake_get_dc(dc_id: int, cdn: bool = False) -> Any:
        return _make_dc(dc_id)

    client._get_dc = _fake_get_dc  # type: ignore[method-assign]

    with (
        patch("tg_bridge.tgtransfer.MTProtoSender", _StubMTProtoSender, create=True),
        patch("tg_bridge.tgtransfer.asyncio.sleep", return_value=None),
    ):
        res = await upload_file_fast(
            client,
            src,
            file_name="retry_test.bin",
            workers=2,
            part_size=8192,
            large_threshold=1024,
        )
    assert isinstance(res, types.InputFileBig)
    assert b"".join(_StubMTProtoSender.uploaded_parts[i] for i in range(4)) == payload

    # Now simulate total parallel connect failure -> must fall back to client.upload_file!
    _StubMTProtoSender.reset()
    _StubMTProtoSender.fail_connect = True
    fallback_calls: list[tuple[Any, str]] = []

    async def _fake_upload_file(file_data: Any, *, file_name: str = "") -> Any:
        fallback_calls.append((file_data, file_name))
        return types.InputFileBig(id=42, parts=4, name=file_name)

    client.upload_file = _fake_upload_file  # type: ignore[method-assign]

    with patch("tg_bridge.tgtransfer.MTProtoSender", _StubMTProtoSender, create=True):
        res_fb = await upload_file_fast(
            client,
            src,
            file_name="retry_test.bin",
            workers=2,
            part_size=8192,
            large_threshold=1024,
        )

    assert isinstance(res_fb, types.InputFileBig)
    assert res_fb.id == 42
    assert fallback_calls == [(src, "retry_test.bin")]


async def test_download_file_fast_falls_back_on_cdn_redirect(tmp_path: Path) -> None:
    _StubMTProtoSender.reset()
    _StubMTProtoSender.return_cdn_redirect = True
    client = _make_real_telethon_client(dc_id=5)

    async def _fake_get_dc(dc_id: int, cdn: bool = False) -> Any:
        return _make_dc(dc_id)

    fallback_payload = b"CDN_FALLBACK_CONTENT"
    fallback_calls: list[str] = []

    async def _fake_download_media(media: Any, *, file: Any = None) -> Any:
        fallback_calls.append(str(file))
        Path(file).write_bytes(fallback_payload)
        return str(file)

    client._get_dc = _fake_get_dc  # type: ignore[method-assign]
    client.download_media = _fake_download_media  # type: ignore[method-assign]

    doc = SimpleNamespace(
        id=9003,
        access_hash=1111,
        file_reference=b"\x09",
        size=32 * 1024,
        dc_id=5,
    )
    out_file = tmp_path / "cdn_out.bin"

    with patch("tg_bridge.tgtransfer.MTProtoSender", _StubMTProtoSender, create=True):
        res = await download_file_fast(
            client,
            SimpleNamespace(document=doc),
            out_path=out_file,
            workers=2,
            part_size=8192,
            large_threshold=1024,
        )

    assert res == out_file
    assert out_file.read_bytes() == fallback_payload
    assert len(fallback_calls) == 1


async def test_large_file_sse_event_delivers_instead_of_poison_pill_degradation(tmp_path: Path) -> None:
    """End-to-end repro of `[消息投递降级: file]` when delivering a >10 MiB WeChat file."""
    _StubMTProtoSender.reset()
    # Real 11 MiB payload (> LARGE_FILE_THRESHOLD = 10 MiB & > STREAM_MEDIA_THRESHOLD_BYTES = 8 MiB)
    payload = b"APK_DATA" * (1408 * 1024)  # 11 MiB

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/wxid_bob:55":
            return httpx.Response(200, headers={"Content-Type": "application/octet-stream"}, content=payload)
        return httpx.Response(404)

    store = Store(tmp_path / "large_file.db")
    store.owner = 42
    store.link("wxid_bob", -100555, "Bob")

    bot = _make_real_telethon_client(dc_id=5)
    sent_messages: list[str] = []
    sent_files: list[dict[str, Any]] = []

    async def _fail_same_dc_export(dc_id: int) -> Any:
        raise errors.DcIdInvalidError(request=functions.auth.ExportAuthorizationRequest(dc_id))

    async def _fake_get_dc(dc_id: int, cdn: bool = False) -> Any:
        return _make_dc(dc_id)

    async def _fake_send_message(chat_id: int, text: str, **kw: Any) -> Any:
        sent_messages.append(text)
        return SimpleNamespace(id=100, message=text)

    async def _fake_send_file(chat_id: int, file: Any, **kw: Any) -> Any:
        sent_files.append({"chat_id": chat_id, "file": file, **kw})
        return SimpleNamespace(id=101, message=kw.get("caption") or "")

    bot._borrow_exported_sender = _fail_same_dc_export  # type: ignore[method-assign]
    bot._get_dc = _fake_get_dc  # type: ignore[method-assign]
    bot.send_message = _fake_send_message  # type: ignore[method-assign]
    bot.send_file = _fake_send_file  # type: ignore[method-assign]

    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="0123456789abcdef0123456789abcdef",
        tg_bot_token="123:ABC",
        data_dir=tmp_path,
        transfer_chunk_size_kb=512,
        transfer_parallel_connections=4,
    )
    core = BridgeCore(cfg, store, wechat, bot, None)
    dispatcher = SSEDispatcher(core, max_concurrency=2)

    try:
        with patch("tg_bridge.tgtransfer.MTProtoSender", _StubMTProtoSender, create=True):
            await dispatcher.submit(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_bob:55",
                        "thread_id": "wxid_bob",
                        "svr_id": "99001",
                        "sender_name": "淡淡定定有钱剩",
                        "is_sender": False,
                        "msg_type": "file",
                        "text": "FlClash-0.9.4-android-arm64.apk.1",
                        "media": {
                            "available": True,
                            "filename": "FlClash-0.9.4-android-arm64.apk.1",
                            "size": len(payload),
                        },
                    },
                }
            )
            await dispatcher.drain()

        assert not any("消息投递降级" in m for m in sent_messages), f"Degraded unexpectedly: {sent_messages}"
        assert len(sent_files) == 1
        uploaded = sent_files[0]["file"]
        assert isinstance(uploaded, types.InputFileBig)
        assert uploaded.name == "FlClash-0.9.4-android-arm64.apk.1"
        assert sent_files[0]["force_document"] is True
        assert b"".join(_StubMTProtoSender.uploaded_parts[i] for i in range(uploaded.parts)) == payload
    finally:
        await wechat.close()
        store.close()
