"""Behavior-driven tests for wechat-box and tg-bridge memory optimizations."""
from __future__ import annotations

import asyncio
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.history_web import HistoryWebController
from tg_bridge.store import Store
from tg_bridge.webapp.moments_ctrl import MomentsWebController
from wechat_box.process import reap_idle_wechat_appex_renderers
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.watcher.contacts_repo import ContactsRepository


def _mk_proc(
    proc_root: Path,
    pid: int,
    ppid: int,
    comm: str,
    cmd: list[str],
    rss_mb: int,
    start_ticks: int,
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"\x00".join(s.encode("utf-8") for s in cmd) + b"\x00")
    (pdir / "status").write_text(f"Name:\t{comm}\nVmRSS:\t{rss_mb * 1024} kB\n", encoding="utf-8")
    fields = ["S", str(ppid)] + ["0"] * 17 + [str(start_ticks)] + ["0"] * 5
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")


def _make_plain_db(path: Path, val: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE kv (v INTEGER)")
    conn.execute("INSERT INTO kv VALUES (?)", (val,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# 1. WeChatAppEx full-tree idle reaping (reproduces live 9-process leak)
# ---------------------------------------------------------------------------


def test_reap_idle_wechat_appex_full_tree_reclaims_capped_3_renderer_leak(tmp_path: Path) -> None:
    """With --renderer-process-limit=3, 3 renderers (<512 MB) + browser/zygote/utility/gpu (>900 MB total)
    MUST be reaped when include_browser=True and no AppEx window is visible."""
    proc_root = tmp_path / "proc_9appex"
    proc_root.mkdir(parents=True, exist_ok=True)
    # uptime = 2000s, CLK_TCK = 100 -> start_ticks=100000 is 1000s old
    (proc_root / "uptime").write_text("2000.00 4000.00\n", encoding="utf-8")

    _mk_proc(proc_root, 42, 7, "wechat", ["/opt/wechat/wechat"], 330, 1000)
    _mk_proc(proc_root, 241, 42, "wxocr", ["/opt/wechat/wxocr"], 119, 1500)
    # Mirror real live container: 1 browser + 2 zygote + 2 utility + 1 gpu + 3 renderers (sum renderers = 353 MB < 512)
    _mk_proc(proc_root, 16778, 42, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox"], 240, 100000)
    _mk_proc(proc_root, 16786, 16778, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=zygote"], 71, 100010)
    _mk_proc(proc_root, 16787, 16778, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=zygote"], 70, 100020)
    _mk_proc(proc_root, 16801, 16778, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=utility"], 103, 100030)
    _mk_proc(proc_root, 16804, 16778, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=gpu-process"], 64, 100040)
    _mk_proc(proc_root, 16824, 16778, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=utility"], 95, 100050)
    _mk_proc(proc_root, 16866, 16786, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 130, 100060)
    _mk_proc(proc_root, 16867, 16786, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 165, 100070)
    _mk_proc(proc_root, 16880, 16786, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 58, 100080)

    killed: list[tuple[int, int]] = []
    reaped = reap_idle_wechat_appex_renderers(
        proc_root=proc_root,
        visible_window_pids={42},
        visible_window_titles=("Weixin", "Moments"),
        include_browser=True,
        min_age_sec=90.0,
        kill_fn=lambda p, s: killed.append((p, s)),
        clk_tck=100,
    )

    assert set(reaped) == {16778, 16786, 16787, 16801, 16804, 16824, 16866, 16867, 16880}
    assert 42 not in reaped
    assert 241 not in reaped
    assert all(sig == signal.SIGTERM for _, sig in killed)


def test_reap_idle_wechat_appex_include_browser_spares_freshly_started_tree(tmp_path: Path) -> None:
    """When any AppEx process started < min_age_sec ago, do NOT kill the browser/helpers prematurely."""
    proc_root = tmp_path / "proc_young_appex"
    proc_root.mkdir(parents=True, exist_ok=True)
    # uptime = 2000s, CLK_TCK = 100 -> start_ticks=199000 is 10s old (< 90s)
    (proc_root / "uptime").write_text("2000.00 4000.00\n", encoding="utf-8")

    _mk_proc(proc_root, 42, 7, "wechat", ["/opt/wechat/wechat"], 330, 1000)
    _mk_proc(proc_root, 16778, 42, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox"], 240, 100000)
    _mk_proc(proc_root, 16866, 16778, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 130, 199000)

    killed: list[tuple[int, int]] = []
    reaped = reap_idle_wechat_appex_renderers(
        proc_root=proc_root,
        visible_window_pids={42},
        visible_window_titles=("Weixin",),
        include_browser=True,
        min_age_sec=90.0,
        kill_fn=lambda p, s: killed.append((p, s)),
        clk_tck=100,
    )
    assert reaped == []
    assert killed == []


def test_reap_idle_wechat_appex_skips_zombie_and_empty_cmdline_processes(tmp_path: Path) -> None:
    """Zombie WeChatAppEx.bin children (state='Z', empty cmdline, no VmRSS) MUST be ignored, never SIGTERM'd."""
    proc_root = tmp_path / "proc_zombies"
    proc_root.mkdir(parents=True, exist_ok=True)
    (proc_root / "uptime").write_text("2000.00 4000.00\n", encoding="utf-8")
    _mk_proc(proc_root, 41, 1, "wechat", ["/opt/wechat/wechat"], 330, 1000)

    zombie_pids = [122, 599, 849, 1103, 1350, 1591, 1834, 2087, 2337, 2582, 2837]
    for zpid in zombie_pids:
        zdir = proc_root / str(zpid)
        zdir.mkdir(parents=True, exist_ok=True)
        (zdir / "comm").write_text("WeChatAppEx.bin\n", encoding="utf-8")
        (zdir / "cmdline").write_bytes(b"")
        (zdir / "status").write_text("Name:\tWeChatAppEx.bin\nState:\tZ (zombie)\n", encoding="utf-8")
        fields = ["Z", "41"] + ["0"] * 17 + ["10000"] + ["0"] * 5
        (zdir / "stat").write_text(f"{zpid} (WeChatAppEx.bin) " + " ".join(fields) + "\n", encoding="utf-8")

    killed: list[tuple[int, int]] = []
    reaped = reap_idle_wechat_appex_renderers(
        proc_root=proc_root,
        visible_window_pids={41},
        visible_window_titles=("Weixin",),
        force_reap_all=True,
        include_browser=True,
        min_age_sec=0.0,
        kill_fn=lambda p, s: killed.append((p, s)),
        clk_tck=100,
    )
    assert reaped == []
    assert killed == []


@pytest.mark.asyncio
async def test_supervisor_periodic_appex_hygiene_reaps_idle_renderers_without_killing_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Periodic watchdog hygiene MUST reclaim leaked idle renderers while keeping WeChatAppEx browser/helpers alive
    so RadiumWMPF never leaks zombies or hits its ~10-restart crash-loop lockout."""
    from wechat_box import process as proc_mod
    from wechat_box.process import ProcessSupervisor, SupervisorConfig

    proc_root = tmp_path / "proc_watchdog_hygiene"
    proc_root.mkdir(parents=True, exist_ok=True)
    (proc_root / "uptime").write_text("2000.00 4000.00\n", encoding="utf-8")

    _mk_proc(proc_root, 42, 7, "wechat", ["/opt/wechat/wechat"], 330, 1000)
    _mk_proc(proc_root, 241, 42, "wxocr", ["/opt/wechat/wxocr"], 119, 1500)
    _mk_proc(proc_root, 16778, 42, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox"], 240, 100000)
    _mk_proc(proc_root, 16786, 16778, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=zygote"], 71, 100010)
    _mk_proc(proc_root, 16801, 16778, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=utility"], 103, 100030)
    _mk_proc(proc_root, 16804, 16778, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=gpu-process"], 64, 100040)
    _mk_proc(proc_root, 16866, 16786, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 130, 100060)
    _mk_proc(proc_root, 16867, 16786, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 165, 100070)
    _mk_proc(proc_root, 16880, 16786, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 58, 100080)

    killed: list[tuple[int, int]] = []
    real_reap = proc_mod.reap_idle_wechat_appex_renderers

    def _wrapped_reap(*args, **kwargs):
        kwargs["proc_root"] = proc_root
        kwargs["kill_fn"] = lambda p, s: killed.append((p, s))
        kwargs["clk_tck"] = 100
        return real_reap(*args, **kwargs)

    monkeypatch.setattr(proc_mod, "query_visible_x11_windows_with_pids", lambda _display: ({42}, ("Weixin",)))
    monkeypatch.setattr(proc_mod, "reap_idle_wechat_appex_renderers", _wrapped_reap)

    sup = ProcessSupervisor(SupervisorConfig(display=":1"))
    reaped = await sup._reap_idle_appex_once()

    assert set(reaped) == {16866, 16867, 16880}
    assert {p for p, _ in killed} == {16866, 16867, 16880}
    # Browser (16778), zygote (16786), utility (16801), gpu (16804), wechat (42), wxocr (241) MUST stay alive
    assert not ({42, 241, 16778, 16786, 16801, 16804} & set(reaped))


# ---------------------------------------------------------------------------
# 2. SQLCipherPool tighter page cache, handle cap & idle handle eviction
# ---------------------------------------------------------------------------


def test_sqlcipher_pool_shrink_memory_closes_idle_handles_and_uses_compact_cache(tmp_path: Path) -> None:
    db_dir = tmp_path / "db_storage"
    _make_plain_db(db_dir / "hot.db", 1)
    _make_plain_db(db_dir / "cold.db", 2)

    pool = SQLCipherPool(db_dir)
    try:
        assert pool._max_open_handles <= 12
        assert pool.query("hot.db", "SELECT v FROM kv") == [{"v": 1}]
        assert pool.query("cold.db", "SELECT v FROM kv") == [{"v": 2}]

        hot_cache_sz = pool._cache["hot.db"].conn.execute("PRAGMA cache_size").fetchone()[0]
        assert abs(int(hot_cache_sz)) <= 4096

        # Age cold.db beyond idle_close_sec (including negative offset simulating fresh VM uptime < 600s)
        pool._cache["cold.db"].last_used_at = -480.0
        cold_conn = pool._cache["cold.db"].conn

        closed_count = pool.shrink_memory(idle_close_sec=300.0)
        assert closed_count == 1
        assert "cold.db" not in pool._cache
        assert "hot.db" in pool._cache
        with pytest.raises(sqlite3.ProgrammingError):
            cold_conn.execute("SELECT 1")
        # hot.db remains queryable after PRAGMA shrink_memory
        assert pool.query("hot.db", "SELECT v FROM kv") == [{"v": 1}]
    finally:
        pool.close()


# ---------------------------------------------------------------------------
# 3. Built-in aiohttp NoVncServer (replaces external websockify process)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_builtin_novnc_server_static_traversal_and_ws_tcp_proxy(tmp_path: Path) -> None:
    from wechat_box.novnc import NoVncServer

    web_dir = tmp_path / "novnc"
    web_dir.mkdir()
    (web_dir / "vnc.html").write_text("<html><body>noVNC OK</body></html>", encoding="utf-8")
    (web_dir / "app.js").write_text("console.log('novnc');", encoding="utf-8")
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")

    # Local echo TCP server simulating Xtigervnc on an ephemeral port
    server_saw_eof = asyncio.Event()

    async def _vnc_echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            writer.write(b"RFB 003.008\n")
            await writer.drain()
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                writer.write(b"ECHO:" + data)
                await writer.drain()
        finally:
            server_saw_eof.set()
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
    await novnc.start()
    try:
        base_url = f"http://127.0.0.1:{novnc.bound_port}"
        async with aiohttp.ClientSession() as sess:
            # Root redirects to vnc.html
            async with sess.get(f"{base_url}/", allow_redirects=False) as resp:
                assert resp.status in (301, 302, 307)
                assert "vnc.html" in resp.headers.get("Location", "")

            # Static asset serves cleanly
            async with sess.get(f"{base_url}/vnc.html") as resp:
                assert resp.status == 200
                assert "noVNC OK" in await resp.text()

            # Traversal outside web_dir is rejected
            async with sess.get(f"{base_url}/..%2fsecret.txt") as resp:
                assert resp.status in (400, 403, 404)
                assert "TOP_SECRET" not in await resp.text()

            # Binary WebSocket proxy on /websockify negotiates `binary` subprotocol & proxies TCP
            async with sess.ws_connect(f"{base_url}/websockify", protocols=("binary",)) as ws:
                assert ws.protocol == "binary"
                greeting = await ws.receive_bytes()
                assert greeting == b"RFB 003.008\n"
                await ws.send_bytes(b"hello-vnc")
                reply = await ws.receive_bytes()
                assert reply == b"ECHO:hello-vnc"

        await asyncio.wait_for(server_saw_eof.wait(), timeout=2.0)
    finally:
        await novnc.stop()
        tcp_server.close()
        await tcp_server.wait_closed()


# ---------------------------------------------------------------------------
# 4. ContactsRepository on-demand bounded emoticon lookup
# ---------------------------------------------------------------------------


def test_contacts_repo_emoticon_lookup_is_on_demand_and_bounded(tmp_path: Path) -> None:
    db_dir = tmp_path / "db_storage"
    db_dir.mkdir(parents=True, exist_ok=True)
    emo_db = db_dir / "emoticon.db"
    conn = sqlite3.connect(str(emo_db))
    conn.execute(
        "CREATE TABLE emoticon (md5 TEXT PRIMARY KEY, cdn_url TEXT, thumb_url TEXT, encrypt_url TEXT, aes_key TEXT)"
    )
    rows = [
        (f"{i:032x}", f"https://cdn.example/{i}.gif", "", "", f"key{i}")
        for i in range(400)
    ]
    conn.executemany("INSERT INTO emoticon VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_dir)
    try:
        repo = ContactsRepository(
            pool,
            db_sig_fn=lambda rel: (1, 1, 0, 0),
            emit_event_fn=lambda t, d: 1,
            on_ready_fn=lambda: None,
            get_self_wxid_fn=lambda: "",
            set_self_wxid_fn=lambda v: None,
            get_self_nickname_fn=lambda: "",
            set_self_nickname_fn=lambda v: None,
        )
        # Looking up one MD5 must NOT eagerly pull all 400 rows into RAM
        hit = repo.lookup_emoticon(f"{42:032x}")
        assert hit is not None
        assert hit["cdn_url"] == "https://cdn.example/42.gif"
        assert hit["aes_key"] == "key42"
        assert len(repo.emoticon_cache) <= 32

        # Looking up > 300 distinct MD5s must keep cache bounded
        for i in range(300):
            res = repo.lookup_emoticon(f"{i:032x}")
            assert res is not None
        assert len(repo.emoticon_cache) <= 256
    finally:
        pool.close()


# ---------------------------------------------------------------------------
# 5. tg-bridge idle memory hygiene, byte-capped web caches & lazy Pillow
# ---------------------------------------------------------------------------


def test_moments_and_history_web_caches_enforce_byte_caps_and_prune_expired(tmp_path: Path) -> None:
    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="123:tok", data_dir=tmp_path)
    store = Store(tmp_path / "bridge.db")
    try:
        assert abs(int(store.db.execute("PRAGMA cache_size").fetchone()[0])) <= 4096
        core = SimpleNamespace(config=cfg, store=store, wechat=SimpleNamespace())
        mctrl = MomentsWebController(core, public_url="https://example.test")
        hctrl = HistoryWebController(core, public_url="https://example.test")

        # Insert 10 x 1 MiB covers into MomentsWebController (must cap <= 8 MiB!)
        big_1m = b"x" * (1024 * 1024)
        past = time.monotonic() - 10.0
        future = time.monotonic() + 600.0
        for i in range(10):
            mctrl._store_cover_cache(f"wx_{i}", big_1m, "image/jpeg", f"rev{i}", expires_at=future)
        assert mctrl._cover_cache_bytes <= 8 * 1024 * 1024
        assert len(mctrl._cover_cache) <= 8

        # Expired entries are actively purged by prune_expired_caches()
        mctrl._store_cover_cache("expired_cov", b"a" * 4096, "image/jpeg", "r0", expires_at=past)
        mctrl._store_avatar_cache("expired_av", b"b" * 4096, "image/jpeg", expires_at=past)
        mctrl._store_oa_cover_cache("expired_oa", b"c" * 4096, "image/jpeg", expires_at=past)
        mctrl._put_moments_media_cache(("m1", 0, "full"), b"d" * 4096, "image/jpeg", '"e1"')
        # Backdate media cache expiry
        raw_m, mime_m, etag_m, _ = mctrl._moments_media_cache[("m1", 0, "full")]
        mctrl._moments_media_cache[("m1", 0, "full")] = (raw_m, mime_m, etag_m, past)

        removed_m = mctrl.prune_expired_caches()
        assert removed_m >= 4
        assert "expired_cov" not in mctrl._cover_cache
        assert "expired_av" not in mctrl._avatar_cache
        assert "expired_oa" not in mctrl._oa_cover_cache
        assert ("m1", 0, "full") not in mctrl._moments_media_cache
        assert mctrl._moments_media_cache_bytes == 0

        # HistoryWebController avatar byte cap & prune_expired_caches()
        for i in range(8):
            hctrl._store_avatar_cache(f"av_{i}", big_1m, "image/jpeg", expires_at=future)
        assert hctrl._avatar_cache_bytes <= 4 * 1024 * 1024
        hctrl._store_avatar_cache("old_av", b"z" * 4096, "image/jpeg", expires_at=past)
        hctrl._media_cache[("u1", "1", "thumb")] = (b"m" * 4096, "image/jpeg", past)
        hctrl._media_cache_bytes += 4096
        removed_h = hctrl.prune_expired_caches()
        assert removed_h >= 2
        assert "old_av" not in hctrl._avatar_cache
        assert ("u1", "1", "thumb") not in hctrl._media_cache
        assert hctrl._media_cache_bytes == 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_bridge_core_run_memory_hygiene_once_prunes_and_shrinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="123:tok", data_dir=tmp_path)
    store = Store(tmp_path / "bridge.db")
    try:
        core = BridgeCore(
            config=cfg,
            store=store,
            wechat=SimpleNamespace(),
            bot=SimpleNamespace(),
        )
        # Seed an expired entry in _album_retries
        core._album_retries.set("tok1", {"items": [{"data": b"0" * 4096}]}, ttl_sec=0.0)
        assert len(core._album_retries._entries) == 1

        shrink_called = False
        orig_shrink = store.shrink_memory

        def _spy_shrink() -> None:
            nonlocal shrink_called
            shrink_called = True
            orig_shrink()

        monkeypatch.setattr(store, "shrink_memory", _spy_shrink)
        trim_mock = AsyncMock(return_value=True)
        monkeypatch.setattr("tg_bridge.core.maybe_trim_memory_async", trim_mock)

        await core.run_memory_hygiene_once()
        assert len(core._album_retries._entries) == 0
        assert core._album_retries.total_bytes == 0
        assert shrink_called
        trim_mock.assert_awaited_once()
    finally:
        store.close()


def test_tg_bridge_media_modules_keep_pillow_lazy_and_core_trims_plugins() -> None:
    """Importing media, formatting, and moments_ctrl keeps PIL unloaded; configure_pil_plugins trims Image._plugins."""
    code = (
        "import sys; "
        "import tg_bridge.media, tg_bridge.formatting, tg_bridge.webapp.moments_ctrl; "
        "loaded = [m for m in sys.modules if m == 'PIL' or m.startswith('PIL.')]; "
        "assert not loaded, f'PIL was eagerly imported: {loaded}'; "
        "from PIL import Image; "
        "from tg_bridge.mem import configure_pil_plugins, _PIL_ALLOWED_PLUGINS; "
        "configure_pil_plugins(); "
        "assert set(Image._plugins).issubset(_PIL_ALLOWED_PLUGINS), Image._plugins"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr or res.stdout
