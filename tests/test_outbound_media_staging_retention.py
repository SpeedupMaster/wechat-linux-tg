"""Regression tests for outbound staged media retention while WeChat uploads asynchronously."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from tg_bridge.client import TargetMismatchError, WeChatdClient
from wechat_box.atspi_tree import AtspiNode
from wechat_box.db_watcher import DBWatcher
from wechat_box.server import WeChatdServer
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.ui_queue import UIQueue
from wechat_box.x11_input import JitterConfig


def _msg_table(thread_id: str) -> str:
    return f"Msg_{hashlib.md5(thread_id.encode('utf-8')).hexdigest()}"


def _create_wcdb(tmp_path: Path, thread_id: str = "wxid_alice", nickname: str = "Alice") -> tuple[Path, Path, Path]:
    db_storage = tmp_path / "db_storage"
    (db_storage / "contact").mkdir(parents=True)
    (db_storage / "message").mkdir(parents=True)
    media_root = tmp_path / "media_root"
    media_root.mkdir(parents=True)

    c_conn = sqlite3.connect(db_storage / "contact" / "contact.db")
    c_conn.execute("CREATE TABLE contact (username TEXT PRIMARY KEY, nick_name TEXT, remark TEXT, local_type INTEGER)")
    c_conn.execute("INSERT INTO contact VALUES (?, ?, '', 1)", (thread_id, nickname))
    c_conn.commit()
    c_conn.close()

    msg_db = db_storage / "message" / "message_0.db"
    m_conn = sqlite3.connect(msg_db)
    tname = _msg_table(thread_id)
    m_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    m_conn.execute("INSERT INTO Name2Id VALUES (?)", (thread_id,))
    m_conn.execute(
        f"""
        CREATE TABLE "{tname}" (
            local_id INTEGER PRIMARY KEY,
            server_id TEXT,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content BLOB,
            packed_info_data BLOB,
            source TEXT
        )
        """
    )
    m_conn.execute(
        f'INSERT INTO "{tname}" VALUES (1, "90001", 1, 1735000001, 0, "seed", NULL, NULL)'
    )
    m_conn.commit()
    m_conn.close()
    return db_storage, media_root, msg_db


class _FakeAtspi:
    def __init__(self, chat_title: str = "Alice") -> None:
        self.chat_title = chat_title

    def get_wechat_root(self) -> AtspiNode:
        return AtspiNode(
            role="application",
            name="wechat",
            children=[
                AtspiNode(
                    role="frame",
                    name="微信",
                    bounds=(0, 0, 1280, 800),
                    children=[
                        AtspiNode(role="push button", name="聊天", bounds=(16, 80, 44, 44)),
                        AtspiNode(role="text", name="搜索", bounds=(80, 18, 220, 32)),
                        AtspiNode(role="label", name=self.chat_title, bounds=(420, 18, 240, 32)),
                        AtspiNode(role="text", name="输入消息", bounds=(380, 660, 860, 110)),
                        AtspiNode(role="push button", name="发送(S)", bounds=(1160, 748, 84, 34)),
                    ],
                )
            ],
        )

    def click_node(self, node: AtspiNode) -> bool:
        return True


class _FakeX11:
    def __init__(self, on_return: Any = None) -> None:
        self.on_return = on_return
        self.clipboard_files: list[list[Path]] = []
        self.clipboard_texts: list[str] = []

    async def set_clipboard_text(self, text: str) -> None:
        self.clipboard_texts.append(text)

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        pass

    async def set_clipboard_files(self, paths: list[Path | str]) -> None:
        self.clipboard_files.append([Path(p) for p in paths])

    async def hotkey(self, *keys: str) -> None:
        pass

    async def key_press(self, key: str) -> None:
        if key.lower() in ("return", "enter") and self.on_return is not None:
            self.on_return(self.clipboard_files[-1] if self.clipboard_files else [])

    async def type_text(self, text: str) -> None:
        pass

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        pass

    async def move_mouse(self, x: int, y: int) -> None:
        pass

    async def capture_screen_png(self) -> bytes:
        return b""


async def _wait_until(predicate: Any, *, timeout: float = 2.0, interval: float = 0.02) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return bool(predicate())


def _insert_outbound_rows(msg_db: Path, thread_id: str, count: int, *, server_id: str = "0") -> list[int]:
    tname = _msg_table(thread_id)
    conn = sqlite3.connect(msg_db)
    try:
        max_id = int(conn.execute(f'SELECT COALESCE(MAX(local_id), 0) FROM "{tname}"').fetchone()[0])
        lids: list[int] = []
        for offset in range(1, count + 1):
            lid = max_id + offset
            conn.execute(
                f'INSERT INTO "{tname}" VALUES (?, ?, 49, ?, 1, ?, NULL, NULL)',
                (lid, server_id, 1735001000 + lid, "<msg><appmsg><type>6</type><title>file</title></appmsg></msg>"),
            )
            lids.append(lid)
        conn.commit()
        return lids
    finally:
        conn.close()


def _update_server_id(msg_db: Path, thread_id: str, local_id: int, server_id: str) -> None:
    tname = _msg_table(thread_id)
    conn = sqlite3.connect(msg_db)
    try:
        conn.execute(f'UPDATE "{tname}" SET server_id = ? WHERE local_id = ?', (server_id, local_id))
        conn.commit()
    finally:
        conn.close()


def _delete_row(msg_db: Path, thread_id: str, local_id: int) -> None:
    tname = _msg_table(thread_id)
    conn = sqlite3.connect(msg_db)
    try:
        conn.execute(f'DELETE FROM "{tname}" WHERE local_id = ?', (local_id,))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_json_shared_staging_retained_while_server_id_zero_then_cleaned_on_ack(tmp_path: Path) -> None:
    """Real Linux WeChat inserts local_id with server_id=0 while uploading large files; staged file must stay intact until server_id!=0."""
    db_storage, media_root, msg_db = _create_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "retention-json-token"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=media_root, poll_interval=0.05)
    atspi = _FakeAtspi("Alice")
    inserted_lids: list[int] = []
    x11 = _FakeX11(on_return=lambda files: inserted_lids.extend(_insert_outbound_rows(msg_db, "wxid_alice", max(1, len(files)), server_id="0")))
    ui_queue = UIQueue(atspi, x11, watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
        outbound_staging_poll_sec=0.03,
        outbound_staging_grace_sec=0.02,
        outbound_staging_ttl_sec=5.0,
    )

    await watcher.start()
    await server.start()
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token=token, staging_dir=staging_dir)
    try:
        payload = b"PK\x03\x04" + b"A" * 65536
        res = await client.send_media(
            "wxid_alice",
            "file",
            payload,
            filename="FlClash-0.9.4-android-arm64.apk",
        )
        assert res["ok"] is True
        assert res["svr_id"] == "0"
        lid = int(res["local_id"])

        pasted_path = x11.clipboard_files[-1][0]
        assert pasted_path.name == "FlClash-0.9.4-android-arm64.apk"
        # Critical assertion: WeChat is still uploading (server_id=="0"), so pasted_path MUST still exist!
        assert pasted_path.is_file(), "Staged file was deleted before WeChat finished uploading!"
        assert pasted_path.read_bytes() == payload

        # Still alive after several poll cycles while server_id remains "0"
        await asyncio.sleep(0.12)
        assert pasted_path.is_file()

        # Simulate WeChat completing CDN upload and writing real server_id
        _update_server_id(msg_db, "wxid_alice", lid, "880000123456789")
        cleaned = await _wait_until(lambda: list(staging_dir.iterdir()) == [], timeout=2.0)
        assert cleaned, f"Expected staging_dir to be cleaned after server_id ack, still has {list(staging_dir.iterdir())}"
    finally:
        await client.close()
        await server.stop()
        await watcher.stop()


@pytest.mark.asyncio
async def test_multipart_send_media_retained_while_server_id_zero_then_cleaned_on_ack(tmp_path: Path) -> None:
    """Multipart fallback must also retain staged file while server_id==0 and clean up once server_id!=0."""
    db_storage, media_root, msg_db = _create_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "retention-mp-token"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=media_root, poll_interval=0.05)
    atspi = _FakeAtspi("Alice")
    x11 = _FakeX11(on_return=lambda files: _insert_outbound_rows(msg_db, "wxid_alice", max(1, len(files)), server_id="0"))
    ui_queue = UIQueue(atspi, x11, watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
        outbound_staging_poll_sec=0.03,
        outbound_staging_grace_sec=0.02,
        outbound_staging_ttl_sec=5.0,
    )

    await watcher.start()
    await server.start()
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token=token, staging_dir=None)
    try:
        payload = b"MP-APK-PAYLOAD-" * 1024
        res = await client.send_media("wxid_alice", "file", payload, filename="FlClash-0.9.4-android-arm64.apk")
        assert res["ok"] is True
        assert res["svr_id"] == "0"
        lid = int(res["local_id"])

        pasted_path = x11.clipboard_files[-1][0]
        assert pasted_path.name == "FlClash-0.9.4-android-arm64.apk"
        assert pasted_path.is_file(), "Multipart staged file was deleted while WeChat was still uploading!"
        assert pasted_path.read_bytes() == payload

        _update_server_id(msg_db, "wxid_alice", lid, "880000999999")
        cleaned = await _wait_until(lambda: list(staging_dir.iterdir()) == [], timeout=2.0)
        assert cleaned, f"Expected staging_dir to be cleaned after ack, still has {list(staging_dir.iterdir())}"
    finally:
        await client.close()
        await server.stop()
        await watcher.stop()


@pytest.mark.asyncio
async def test_send_media_batch_retained_until_all_items_uploaded(tmp_path: Path) -> None:
    """Batch media staging must remain on disk until EVERY confirmed item receives a non-zero server_id."""
    db_storage, media_root, msg_db = _create_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    token = "retention-batch-token"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=media_root, poll_interval=0.05)
    atspi = _FakeAtspi("Alice")
    x11 = _FakeX11(on_return=lambda files: _insert_outbound_rows(msg_db, "wxid_alice", max(1, len(files)), server_id="0"))
    ui_queue = UIQueue(atspi, x11, watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
        outbound_staging_poll_sec=0.03,
        outbound_staging_grace_sec=0.02,
        outbound_staging_ttl_sec=5.0,
    )

    await watcher.start()
    await server.start()
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token=token, staging_dir=staging_dir)
    try:
        res = await client.send_media_batch(
            "wxid_alice",
            [
                {"data": b"file-one-bytes", "filename": "part1.bin", "kind": "file"},
                {"data": b"file-two-bytes", "filename": "part2.bin", "kind": "file"},
            ],
        )
        assert res["ok"] is True
        items = res["items"]
        assert len(items) == 2
        pasted = x11.clipboard_files[-1]
        assert [p.name for p in pasted] == ["part1.bin", "part2.bin"]
        assert all(p.is_file() for p in pasted)

        # Only first item finishes uploading -> batch dir MUST stay alive for item 2!
        _update_server_id(msg_db, "wxid_alice", int(items[0]["local_id"]), "77001")
        await asyncio.sleep(0.12)
        assert pasted[1].is_file(), "Batch staging was deleted before second item finished uploading!"

        # Second item finishes uploading -> batch dir is now cleaned up!
        _update_server_id(msg_db, "wxid_alice", int(items[1]["local_id"]), "77002")
        cleaned = await _wait_until(lambda: list(staging_dir.iterdir()) == [], timeout=2.0)
        assert cleaned, f"Expected staging_dir to be cleaned after all items acked, still has {list(staging_dir.iterdir())}"
    finally:
        await client.close()
        await server.stop()
        await watcher.stop()


@pytest.mark.asyncio
async def test_outbound_staging_cleaned_on_row_deletion_ttl_expiry_error_and_startup_sweep(tmp_path: Path) -> None:
    """Verify cleanup when user deletes pending row, when TTL expires, when send fails (409), and on startup sweep."""
    db_storage, media_root, msg_db = _create_wcdb(tmp_path)
    staging_dir = tmp_path / "staging"
    stale_out = staging_dir / "wxout_orphaned_prev"
    stale_out.mkdir(parents=True)
    (stale_out / "old.apk").write_bytes(b"stale")
    token = "retention-edge-token"

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=media_root, poll_interval=0.05)
    atspi = _FakeAtspi("Alice")
    x11 = _FakeX11(on_return=lambda files: _insert_outbound_rows(msg_db, "wxid_alice", max(1, len(files)), server_id="0"))
    ui_queue = UIQueue(atspi, x11, watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=ui_queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
        outbound_staging_poll_sec=0.03,
        outbound_staging_grace_sec=0.02,
        outbound_staging_ttl_sec=0.25,
    )

    await watcher.start()
    await server.start()
    # 1. Startup orphan sweep removed wxout_orphaned_prev
    assert list(staging_dir.iterdir()) == []

    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token=token, staging_dir=staging_dir)
    try:
        # 2. Row deleted from WCDB while server_id == "0" -> cleaned up promptly
        res1 = await client.send_media("wxid_alice", "file", b"delete-me", filename="del.bin")
        assert x11.clipboard_files[-1][0].is_file()
        _delete_row(msg_db, "wxid_alice", int(res1["local_id"]))
        assert await _wait_until(lambda: list(staging_dir.iterdir()) == [], timeout=1.5)

        # 3. Never acked -> TTL expires and cleans up
        await client.send_media("wxid_alice", "file", b"ttl-expire", filename="ttl.bin")
        assert x11.clipboard_files[-1][0].is_file()
        assert await _wait_until(lambda: list(staging_dir.iterdir()) == [], timeout=1.5)

        # 4. Target mismatch (409) -> adopted dir cleaned up immediately on error
        atspi.chat_title = "WrongPerson"
        with pytest.raises(TargetMismatchError):
            await client.send_media("wxid_alice", "file", b"mismatch", filename="bad.bin")
        assert list(staging_dir.iterdir()) == []

        # 5. External JSON file_path outside staging_dir is never moved or deleted
        atspi.chat_title = "Alice"
        external_file = tmp_path / "caller_owned.apk"
        external_file.write_bytes(b"keep-me-forever")
        async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {token}"}) as http:
            async with http.post(
                f"http://127.0.0.1:{server.bound_port}/v1/send/media",
                json={"thread_id": "wxid_alice", "kind": "file", "file_path": str(external_file)},
            ) as resp:
                assert resp.status == 200
                body = await resp.json()
                assert x11.clipboard_files[-1][0] == external_file.resolve()
                _update_server_id(msg_db, "wxid_alice", int(body["local_id"]), "77999")
        await asyncio.sleep(0.12)
        assert external_file.is_file()
        assert external_file.read_bytes() == b"keep-me-forever"
    finally:
        await client.close()
        await server.stop()
        await watcher.stop()
