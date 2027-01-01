"""Tests for WeChat 4.x contact detail parsing, contact/directory REST APIs, and Contacts/Directory Mini Apps."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from wechat_box.db_watcher import DBWatcher
from wechat_box.sqlcipher_pool import SQLCipherPool


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    v = int(val)
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_varint(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _pb_bytes(field_num: int, data: bytes | str) -> bytes:
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def _build_v4_contact_db(db_storage: Path) -> Path:
    """Create a realistic Linux WeChat 4.x contact/contact.db matching live schema."""
    db_path = db_storage / "contact" / "contact.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE contact (
            id INTEGER PRIMARY KEY,
            username TEXT UNIQUE,
            local_type INTEGER DEFAULT 0,
            alias TEXT DEFAULT '',
            encrypt_username TEXT DEFAULT '',
            flag INTEGER DEFAULT 0,
            delete_flag INTEGER DEFAULT 0,
            verify_flag INTEGER DEFAULT 0,
            remark TEXT DEFAULT '',
            remark_quan_pin TEXT DEFAULT '',
            remark_pin_yin_initial TEXT DEFAULT '',
            nick_name TEXT DEFAULT '',
            pin_yin_initial TEXT DEFAULT '',
            quan_pin TEXT DEFAULT '',
            big_head_url TEXT DEFAULT '',
            small_head_url TEXT DEFAULT '',
            head_img_md5 TEXT DEFAULT '',
            chat_room_notify INTEGER DEFAULT 0,
            is_in_chat_room INTEGER DEFAULT 0,
            description TEXT DEFAULT '',
            extra_buffer BLOB,
            chat_room_type INTEGER DEFAULT 0
        );
        CREATE TABLE contact_label (
            label_id_ INTEGER PRIMARY KEY,
            label_name_ TEXT,
            sort_order_ INTEGER DEFAULT 0
        );
        CREATE TABLE openim_wording (
            lang_id INTEGER DEFAULT 0,
            app_id TEXT DEFAULT '',
            wording_id TEXT DEFAULT '',
            wording TEXT DEFAULT '',
            pinyin TEXT DEFAULT '',
            quan_pin TEXT DEFAULT '',
            update_time INTEGER DEFAULT 0,
            ext_buffer BLOB
        );
        CREATE TABLE biz_info (
            id INTEGER PRIMARY KEY,
            username TEXT,
            type INTEGER DEFAULT 0,
            accept_type INTEGER DEFAULT 0,
            child_type INTEGER DEFAULT 0,
            home_url TEXT DEFAULT '',
            version INTEGER DEFAULT 0,
            sync_version TEXT DEFAULT '',
            external_info TEXT DEFAULT '',
            brand_info TEXT DEFAULT '',
            brand_icon_url TEXT DEFAULT '',
            brand_list TEXT DEFAULT '',
            brand_flag INTEGER DEFAULT 0,
            belong TEXT DEFAULT '',
            ext_buffer BLOB
        );
        CREATE TABLE name2id (
            username TEXT
        );
        CREATE TABLE chat_room (
            id INTEGER PRIMARY KEY,
            username TEXT,
            owner TEXT,
            ext_buffer BLOB
        );
        CREATE TABLE chat_room_info_detail (
            room_id_ INTEGER PRIMARY KEY,
            username_ TEXT,
            announcement_ TEXT,
            announcement_editor_ TEXT,
            announcement_publish_time_ INTEGER,
            chat_room_status_ INTEGER,
            xml_announcement_ TEXT,
            ext_buffer_ BLOB
        );
        CREATE TABLE chatroom_member (
            room_id INTEGER,
            member_id INTEGER
        );
        """
    )

    # Labels
    conn.execute("INSERT INTO contact_label VALUES (10, '家人', 1)")
    conn.execute("INSERT INTO contact_label VALUES (20, '工作伙伴', 2)")

    # OpenIM wording inside contact.db
    conn.execute(
        "INSERT INTO openim_wording (lang_id, app_id, wording_id, wording) VALUES (0, '3552365301', 'W_CORP_01', '星辰科技')"
    )

    # 1) Normal starred + pinned friend with full extra_buffer (gender=2, sig, CN/Sichuan/Chengdu, source=30, labels=10,20, added_at=1607053654)
    eb_alice = (
        _pb_varint(2, 2)
        + _pb_bytes(4, "保持热爱，奔赴山海")
        + _pb_bytes(5, "CN")
        + _pb_bytes(6, "Sichuan")
        + _pb_bytes(7, "Chengdu")
        + _pb_varint(8, 30)
        + _pb_bytes(30, "10,20")
        + _pb_varint(41, 1607053654)
    )
    conn.execute(
        """
        INSERT INTO contact (id, username, local_type, alias, flag, delete_flag, verify_flag,
                             remark, remark_quan_pin, remark_pin_yin_initial, nick_name,
                             big_head_url, description, extra_buffer)
        VALUES (1, 'wxid_alice', 1, 'alice_wx', ?, 0, 0,
                '宝子', 'baozi', 'bz', 'Alice',
                'https://avatar/alice', '老同学，住在高新区', ?)
        """,
        (0x1 | 0x2 | 0x40 | 0x800, eb_alice),
    )

    # 2) Friend with muted + hide_my_posts + hide_their_posts (0x10301)
    eb_bob = _pb_varint(2, 1) + _pb_varint(8, 14)
    conn.execute(
        """
        INSERT INTO contact (id, username, local_type, alias, flag, delete_flag, verify_flag,
                             remark, nick_name, extra_buffer)
        VALUES (2, 'wxid_bob', 1, 'bob88', ?, 0, 0, '鲍勃', 'Bob', ?)
        """,
        (0x1 | 0x100 | 0x200 | 0x10000, eb_bob),
    )

    # 3) Chats-only friend (0x800203)
    conn.execute(
        """
        INSERT INTO contact (id, username, local_type, alias, flag, delete_flag, verify_flag,
                             remark, nick_name, extra_buffer)
        VALUES (3, 'wxid_vendor', 1, '', ?, 0, 0, '业务-王经理', '王经理', ?)
        """,
        (0x1 | 0x2 | 0x200 | 0x800000, _pb_varint(8, 15)),
    )

    # 4) Blocked friend (0x9)
    conn.execute(
        """
        INSERT INTO contact (id, username, local_type, alias, flag, delete_flag, verify_flag,
                             remark, nick_name)
        VALUES (4, 'wxid_blocked', 1, 'blk_user', ?, 0, 0, '', '拉黑测试')
        """,
        (0x1 | 0x8,),
    )

    # 5) Group-only stranger (local_type=3, flag=0x4)
    conn.execute(
        """
        INSERT INTO contact (id, username, local_type, flag, delete_flag, nick_name)
        VALUES (5, 'wxid_stranger', 3, 4, 0, '群友甲')
        """
    )

    # 6) WeCom friend (local_type=5) with app_id, wording_id, custom_info JSON, channelsUsername
    custom_json = json.dumps(
        {
            "custom_info": [
                {"title": "职位", "text": "产品总监"},
                {"title": "官网", "text": "点击访问", "action": {"url": "https://example.com"}},
            ]
        },
        ensure_ascii=False,
    )
    eb_wecom = (
        _pb_bytes(1, "3552365301")
        + _pb_bytes(2, "W_CORP_01")
        + _pb_bytes(4, _pb_varint(1, 1) + _pb_bytes(2, custom_json))
        + _pb_bytes(9, "v2_060000231003channels")
    )
    conn.execute(
        """
        INSERT INTO contact (id, username, local_type, flag, delete_flag, remark, nick_name, extra_buffer)
        VALUES (6, 'wm_chen@openim', 5, 1, 0, '陈总', 'Chen', ?)
        """,
        (eb_wecom,),
    )

    # 7) WeCom non-friend group member (local_type=6)
    conn.execute(
        """
        INSERT INTO contact (id, username, local_type, flag, delete_flag, nick_name)
        VALUES (7, 'wm_stranger@openim', 6, 0, 0, '企微群友')
        """
    )

    # 8) Official Account with biz_info
    conn.execute(
        """
        INSERT INTO contact (id, username, local_type, alias, flag, delete_flag, verify_flag,
                             nick_name, extra_buffer)
        VALUES (8, 'gh_tech_daily', 1, 'techdaily', ?, 0, 24, '科技日报', ?)
        """,
        (0x1 | 0x2 | 0x40, _pb_bytes(4, "专注前沿科技动态")),
    )
    conn.execute(
        """
        INSERT INTO biz_info (id, username, type, child_type, home_url, external_info, brand_info)
        VALUES (1, 'gh_tech_daily', 1, 0, 'https://mp.weixin.qq.com/s/home',
                '{"VerifySource":{"Description":"科技日报社有限公司"}}', '')
        """
    )

    # 9) Folded unsaved group (local_type=2, flag=0x10000002) with integer chatroom_member + chat_room_info_detail
    conn.execute(
        """
        INSERT INTO contact (id, username, local_type, flag, delete_flag, nick_name, chat_room_notify, is_in_chat_room)
        VALUES (9, '999@chatroom', 2, ?, 0, '核心项目群', 0, 1)
        """,
        (0x2 | 0x10000000,),
    )
    conn.execute("INSERT INTO name2id (rowid, username) VALUES (1, 'wxid_alice')")
    conn.execute("INSERT INTO name2id (rowid, username) VALUES (2, 'wxid_bob')")
    conn.execute("INSERT INTO name2id (rowid, username) VALUES (9, '999@chatroom')")
    conn.execute("INSERT INTO chat_room (id, username, owner) VALUES (9, '999@chatroom', 'wxid_alice')")
    conn.execute(
        "INSERT INTO chat_room_info_detail (room_id_, username_, announcement_) VALUES (9, '999@chatroom', '周五发版前冻结代码')"
    )
    conn.execute("INSERT INTO chatroom_member (room_id, member_id) VALUES (9, 1)")
    conn.execute("INSERT INTO chatroom_member (room_id, member_id) VALUES (9, 2)")

    conn.commit()
    conn.close()
    return db_path


def test_v4_contact_db_parses_extra_buffer_flags_labels_wecom_oa_and_groups(tmp_path: Path) -> None:
    db_storage = tmp_path / "account" / "db_storage"
    _build_v4_contact_db(db_storage)

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, event_db_path=tmp_path / "events.db", bootstrap_from_zero=True)
    try:
        contacts = {c["wxid"]: c for c in watcher.get_contacts()}

        # 1) Alice: gender, signature, region_parts, source_code, added_at, description, labels, starred, pinned
        alice = contacts["wxid_alice"]
        assert alice["relation"] == "friend"
        assert alice["gender"] == "female"
        assert alice["signature"] == "保持热爱，奔赴山海"
        assert alice["region_parts"] == {"country": "CN", "province": "Sichuan", "city": "Chengdu"}
        assert alice["source_code"] == 30
        assert alice["added_at"] == 1607053654
        assert alice["description"] == "老同学，住在高新区"
        assert alice["is_starred"] is True
        assert alice["is_pinned"] is True
        assert alice["is_blocked"] is False
        assert alice["is_muted"] is False
        assert alice["privacy"] == {"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False}
        assert [lb["name"] for lb in alice["labels"]] == ["家人", "工作伙伴"]

        # 2) Bob: muted + hide_my_posts (0x100) + hide_their_posts (0x10000)
        bob = contacts["wxid_bob"]
        assert bob["relation"] == "friend"
        assert bob["gender"] == "male"
        assert bob["source_code"] == 14
        assert bob["is_muted"] is True
        assert bob["privacy"] == {"chatsOnly": False, "hideMyPosts": True, "hideTheirPosts": True}

        # 3) Vendor: chats_only (0x800000) + muted (0x200)
        vendor = contacts["wxid_vendor"]
        assert vendor["relation"] == "friend"
        assert vendor["is_muted"] is True
        assert vendor["privacy"]["chatsOnly"] is True

        # 4) Blocked friend (0x8)
        blocked = contacts["wxid_blocked"]
        assert blocked["relation"] == "friend"
        assert blocked["is_blocked"] is True

        # 5) Group stranger (local_type=3)
        stranger = contacts["wxid_stranger"]
        assert stranger["relation"] == "non_contact"

        # 6) WeCom friend (local_type=5): company from contact.db openim_wording + customInfo + channelsUsername
        wecom = contacts["wm_chen@openim"]
        assert wecom["is_wecom"] is True
        assert wecom["relation"] == "friend"
        assert wecom["organization"] == "星辰科技"
        assert wecom["wecom_info"]["company"] == "星辰科技"
        assert wecom["wecom_info"]["channelsUsername"] == "v2_060000231003channels"
        assert len(wecom["wecom_info"]["customInfo"]) == 2
        assert wecom["wecom_info"]["customInfo"][0] == {"title": "职位", "text": "产品总监", "url": "", "tel": "", "mailTo": ""}
        assert wecom["wecom_info"]["customInfo"][1]["url"] == "https://example.com"

        # 7) WeCom non-friend group member (local_type=6)
        assert contacts["wm_stranger@openim"]["relation"] == "non_contact"

        # 8) Official account with biz_info + extra_buffer signature + starred
        oa = contacts["gh_tech_daily"]
        assert oa["is_official_account"] is True
        assert oa["is_starred"] is True
        assert oa["signature"] == "专注前沿科技动态"
        assert oa["oa_info"]["verify_info"] == "科技日报社有限公司"
        assert oa["oa_info"]["verified"] is True

        # 9) Folded group + 4.x underscored chat_room_info_detail + integer chatroom_member
        grp = contacts["999@chatroom"]
        assert grp["is_group"] is True
        assert grp["is_folded"] is True
        assert grp["saved_to_contacts"] is False
        assert grp["announcement"] == "周五发版前冻结代码"
        assert grp["member_count"] == 2
        gm = watcher.get_group_members("999@chatroom")
        assert gm is not None
        assert [m["wxid"] for m in gm["members"]] == ["wxid_alice", "wxid_bob"]

        # 10) Labels list endpoint backing method
        labels = watcher.get_contact_labels()
        assert labels == [
            {"id": 10, "name": "家人", "sort_order": 1},
            {"id": 20, "name": "工作伙伴", "sort_order": 2},
        ]
    finally:
        watcher._event_store.close()
        pool.close()


def _make_tg_init_data(bot_token: str, user_id: int, *, auth_date: int | None = None) -> str:
    import hashlib
    import hmac
    import time
    from urllib.parse import urlencode

    pairs = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "user": json.dumps({"id": int(user_id), "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    pairs["hash"] = sig
    return urlencode(pairs)


class _DummyWeChatClient:
    def __init__(
        self,
        contacts: list[dict[str, Any]],
        labels: list[dict[str, Any]],
        requests: list[dict[str, Any]],
    ) -> None:
        self._contacts_list = contacts
        self._labels_list = labels
        self._requests_list = requests
        self.accepted: list[dict[str, Any]] = []
        self.avatar_bytes = b"\x89PNG\r\n\x1a\nFAKE_AVATAR_PNG"

    async def contacts(self) -> list[dict[str, Any]]:
        return [dict(c) for c in self._contacts_list]

    async def contact_labels(self) -> list[dict[str, Any]]:
        return [dict(lb) for lb in self._labels_list]

    async def friend_requests(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(r) for r in self._requests_list[:limit]]

    async def accept_friend(self, **kwargs: Any) -> dict[str, Any]:
        self.accepted.append(dict(kwargs))
        wxid = str(kwargs.get("wxid") or "")
        if wxid and not any(c["wxid"] == wxid for c in self._contacts_list):
            self._contacts_list.append(
                {
                    "wxid": wxid,
                    "alias": "",
                    "nickname": str(kwargs.get("nickname") or wxid),
                    "remark": "",
                    "is_group": False,
                    "is_official_account": False,
                    "is_muted": False,
                    "is_pinned": False,
                    "is_starred": False,
                    "is_blocked": False,
                    "is_folded": False,
                    "relation": "friend",
                }
            )
        return {"ok": True}

    async def avatar(self, wx_id: str) -> bytes | None:
        return self.avatar_bytes if wx_id != "wxid_no_avatar" else None


class _DummyCallsManager:
    def __init__(self) -> None:
        self.dialed: list[dict[str, Any]] = []

    async def start_outbound_call(self, **kwargs: Any) -> dict[str, Any]:
        self.dialed.append(dict(kwargs))
        return {"ok": True, "message": "ok"}


class _DummyBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> dict[str, Any]:
        rec = {"chat_id": chat_id, "text": text, **kwargs}
        self.sent.append(rec)
        return rec


class _DummyCore:
    def __init__(
        self,
        tmp_path: Path,
        wechat: _DummyWeChatClient,
        *,
        public_url: str = "https://wx.example.com",
        web_app_name: str = "wxapp",
        owner_id: int = 123456,
        bot_token: str = "123456:TEST_BOT_TOKEN",
    ) -> None:
        from types import SimpleNamespace

        from tg_bridge.reader import ReaderServer
        from tg_bridge.social import SocialLinkFetcher
        from tg_bridge.store import Store

        self.config = SimpleNamespace(
            tg_bot_token=bot_token,
            skip_threads=set(),
            novnc_port=6080,
            voice_stt_auto="off",
            cf_account_id="",
            cf_api_token="",
            sticker_pack_auto="off",
        )
        self.store = Store(tmp_path / "bridge.db")
        self.store.owner = owner_id
        self.store.set("self_wxid", "wxid_self")
        self.wechat = wechat
        self.bot = _DummyBot()
        self.calls = _DummyCallsManager()
        self.relay_enabled = True
        self.relay_ready = True
        self.user_ready = True
        self.mode = "groups"
        self._bot_username_cache = "my_wx_bot"
        self._contacts: dict[str, dict[str, Any]] = {c["wxid"]: dict(c) for c in wechat._contacts_list}
        self.resolved_targets: list[str] = []
        self.reader = ReaderServer(
            self.store,
            SocialLinkFetcher(self.store),
            core=self,
            public_url=public_url,
            web_app_name=web_app_name,
        )

    async def _get_bot_username(self) -> str:
        return self._bot_username_cache

    async def refresh_contacts(self) -> list[dict[str, Any]]:
        items = await self.wechat.contacts()
        self._contacts = {c["wxid"]: dict(c) for c in items if c.get("wxid")}
        return items

    def contact_display_name(self, wx_id: str, fallback: str = "") -> str:
        c = self._contacts.get(wx_id) or {}
        return str(c.get("remark") or c.get("nickname") or c.get("alias") or fallback or wx_id)

    def resolve_thread_for_tg(self, chat_id: int, topic_id: int = 0) -> str | None:
        return self.store.thread_for_chat(chat_id)

    async def resolve_target(
        self,
        wx_id: str,
        *,
        is_group: bool = False,
        is_official_account: bool = False,
        fallback_name: str = "",
    ) -> tuple[int, int]:
        self.resolved_targets.append(wx_id)
        tg_chat = -1001234567890
        self.store.link(wx_id, tg_chat, fallback_name or wx_id)
        return tg_chat, 0


@pytest.mark.asyncio
async def test_wechatd_contact_labels_and_friend_requests_endpoints(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    from wechat_box.server import WeChatdServer

    db_storage = tmp_path / "account" / "db_storage"
    _build_v4_contact_db(db_storage)

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, event_db_path=tmp_path / "events.db", bootstrap_from_zero=True)
    watcher._record_and_emit_friend_request(
        {
            "request_id": "fr_001",
            "wxid": "wxid_newbie",
            "nickname": "新朋友小李",
            "greeting": "你好，我是小李",
            "create_time": 1700000100,
        }
    )

    class _DummyUIQueue:
        queue_depth = 0

    server = WeChatdServer(
        token="secret-tok",
        watcher=watcher,
        ui_queue=_DummyUIQueue(),  # type: ignore[arg-type]
        atspi=None,  # type: ignore[arg-type]
    )
    headers = {"Authorization": "Bearer secret-tok"}
    try:
        async with TestClient(TestServer(server.app)) as cli:
            r_lbl = await cli.get("/v1/contact-labels", headers=headers)
            assert r_lbl.status == 200
            lbl_data = await r_lbl.json()
            assert lbl_data["ok"] is True
            assert [lb["name"] for lb in lbl_data["labels"]] == ["家人", "工作伙伴"]

            r_req = await cli.get("/v1/friends/requests", headers=headers)
            assert r_req.status == 200
            req_data = await r_req.json()
            assert req_data["ok"] is True
            assert len(req_data["requests"]) == 1
            assert req_data["requests"][0]["request_id"] == "fr_001"
            assert req_data["requests"][0]["nickname"] == "新朋友小李"
    finally:
        watcher._event_store.close()
        pool.close()


@pytest.mark.asyncio
async def test_contacts_and_directory_miniapp_end_to_end(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    db_storage = tmp_path / "account" / "db_storage"
    _build_v4_contact_db(db_storage)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, event_db_path=tmp_path / "events.db", bootstrap_from_zero=True)
    try:
        wx_contacts = watcher.get_contacts()
        wx_labels = watcher.get_contact_labels()
    finally:
        watcher._event_store.close()
        pool.close()

    wx_reqs = [
        {
            "request_id": "fr_100",
            "wxid": "wxid_new_friend",
            "nickname": "阿强",
            "greeting": "交个朋友",
            "create_time": 1700000200,
        }
    ]
    wechat = _DummyWeChatClient(wx_contacts, wx_labels, wx_reqs)
    core = _DummyCore(tmp_path, wechat)
    init_data = _make_tg_init_data(core.config.tg_bot_token, user_id=123456)
    other_init_data = _make_tg_init_data(core.config.tg_bot_token, user_id=999999)

    try:
        async with TestClient(TestServer(core.reader.app)) as cli:
            # 1) Root dispatcher routes d_main & c_u_wxid_alice
            r_dir_shell = await cli.get("/?tgWebAppStartParam=d_main")
            assert r_dir_shell.status == 200
            assert "frame-src 'self'" in r_dir_shell.headers["Content-Security-Policy"]
            dir_html = await r_dir_shell.text()
            assert '"eid": "main"' in dir_html

            r_ct_shell = await cli.get("/?tgWebAppStartParam=c_u_wxid_alice")
            assert r_ct_shell.status == 200
            ct_html = await r_ct_shell.text()
            assert '"eid": "u_wxid_alice"' in ct_html

            # 2) Auth rejects missing auth & non-owner initData
            r_unauth = await cli.post("/directory/main/data", json={"action": "get"})
            assert r_unauth.status == 403
            r_wrong = await cli.post("/directory/main/data", json={"action": "get", "initData": other_init_data})
            assert r_wrong.status == 403

            # 3) Directory snapshot (friends, starred, chatsOnly, groups, folded, labels, wecom, oa, blocked, pendingRequests)
            r_dir = await cli.post("/directory/main/data", json={"action": "get", "initData": init_data})
            assert r_dir.status == 200
            ddata = await r_dir.json()
            dir_ticket = ddata["ticket"]
            assert ddata["capabilities"]["addFriend"] is False
            assert ddata["capabilities"]["syncContacts"] is True
            assert ddata["counts"]["friends"] == 3  # alice, bob, vendor (blocked excluded, stranger excluded)
            assert ddata["counts"]["starred"] == 1
            assert ddata["counts"]["chatsOnly"] == 1
            assert ddata["counts"]["blocked"] == 1
            assert ddata["counts"]["wecom"] == 1
            assert ddata["counts"]["oa"] == 1
            assert ddata["counts"]["groups"] == 1
            assert ddata["counts"]["foldedGroups"] == 1
            assert ddata["counts"]["labels"] == 2
            assert ddata["counts"]["pendingRequests"] == 1

            # 4) Directory -> open_contact returns embedded contact URL; open_chat binds and returns t.me jump URL
            r_oc = await cli.post(
                "/directory/main/data",
                json={"action": "open_contact", "uid": "wxid_alice", "ticket": dir_ticket},
            )
            assert r_oc.status == 200
            assert (await r_oc.json())["pageUrl"] == "/contact/u_wxid_alice?embedded=1&back=1"

            r_chat = await cli.post(
                "/directory/main/data",
                json={"action": "open_chat", "wxId": "999@chatroom", "name": "核心项目群", "ticket": dir_ticket},
            )
            assert r_chat.status == 200
            assert (await r_chat.json())["chatUrl"].startswith("https://t.me/c/")
            assert "999@chatroom" in core.resolved_targets

            # 5) Directory -> requests & accept_request
            r_reqs = await cli.post("/directory/main/data", json={"action": "requests", "ticket": dir_ticket})
            assert r_reqs.status == 200
            reqs_json = await r_reqs.json()
            assert len(reqs_json["requests"]) == 1
            assert reqs_json["requests"][0]["actionable"] is True

            r_acc = await cli.post(
                "/directory/main/data",
                json={"action": "accept_request", "requestId": "fr_100", "ticket": dir_ticket},
            )
            assert r_acc.status == 200
            acc_json = await r_acc.json()
            assert acc_json["ok"] is True
            assert len(wechat.accepted) == 1
            assert acc_json["counts"]["friends"] == 4
            assert acc_json["counts"]["pendingRequests"] == 0

            # 6) Directory -> oa_detail
            r_oa = await cli.post(
                "/directory/main/data",
                json={"action": "oa_detail", "uid": "gh_tech_daily", "ticket": dir_ticket},
            )
            assert r_oa.status == 200
            oa_obj = (await r_oa.json())["oa"]
            assert oa_obj["name"] == "科技日报"
            assert oa_obj["verifyInfo"] == "科技日报社有限公司"
            assert oa_obj["signature"] == "专注前沿科技动态"

            # 7) Contact Profile -> get (Alice) checks localized region, source, addedAt, description, labels, privacy, flags
            r_alice = await cli.post("/contact/u_wxid_alice/data", json={"action": "get", "initData": init_data})
            assert r_alice.status == 200
            adata = await r_alice.json()
            c_alice = adata["contact"]
            ct_ticket = adata["ticket"]
            assert c_alice["displayName"] == "宝子"
            assert c_alice["nickname"] == "Alice"
            assert c_alice["alias"] == "alice_wx"
            assert c_alice["gender"] == "female"
            assert c_alice["region"] == "四川 成都"
            assert c_alice["signature"] == "保持热爱，奔赴山海"
            assert c_alice["description"] == "老同学，住在高新区"
            assert c_alice["source"] == "通过扫一扫添加"
            assert c_alice["addedAt"] == "2020-12-04"
            assert c_alice["starred"] is True
            assert c_alice["pinned"] is True
            assert [lb["name"] for lb in c_alice["labels"]] == ["家人", "工作伙伴"]
            assert c_alice["canMessage"] is True
            assert c_alice["canCall"] is True
            assert c_alice["showCallButton"] is True
            assert c_alice["callDisabled"] is False
            assert c_alice["canEditRemark"] is False
            assert c_alice["canEditPrivacy"] is False
            assert c_alice["canEditChatSettings"] is False
            assert c_alice["momentsUrl"] == ""
            assert c_alice["momentsPageUrl"] == ""

            # 7a) When relay VoIP is disabled or not logged in, call button remains visible but disabled
            core.relay_enabled = False
            r_alice_nocall = await cli.post("/contact/u_wxid_alice/data", json={"action": "get", "ticket": ct_ticket})
            assert r_alice_nocall.status == 200
            c_nocall = (await r_alice_nocall.json())["contact"]
            assert c_nocall["canCall"] is False
            assert c_nocall["showCallButton"] is True
            assert c_nocall["callDisabled"] is True
            assert c_nocall["callDisabledReason"] == "未开启音视频通话"

            core.relay_enabled = True
            core.relay_ready = False
            r_alice_norelay = await cli.post("/contact/u_wxid_alice/data", json={"action": "get", "ticket": ct_ticket})
            assert r_alice_norelay.status == 200
            c_norelay = (await r_alice_norelay.json())["contact"]
            assert c_norelay["canCall"] is False
            assert c_norelay["showCallButton"] is True
            assert c_norelay["callDisabled"] is True
            assert c_norelay["callDisabledReason"] == "未登录辅助通话号"
            core.relay_ready = True

            # 7b) Signed-URL browser flow (no initData, using HMAC sig) also succeeds
            alice_signed_url = core.reader.build_contact_url("wxid_alice", signed=True)
            assert alice_signed_url is not None and "?sig=" in alice_signed_url
            alice_sig = alice_signed_url.split("?sig=", 1)[1]
            r_alice_sig = await cli.post("/contact/u_wxid_alice/data", json={"action": "get", "sig": alice_sig})
            assert r_alice_sig.status == 200
            asig_data = await r_alice_sig.json()
            assert asig_data["contact"]["displayName"] == "宝子"
            assert asig_data["contact"]["momentsPageUrl"] == ""

            # 8) Contact Profile -> WeCom contact (wm_chen@openim requires token entry via directory open_contact)
            r_wc_open = await cli.post(
                "/directory/main/data",
                json={"action": "open_contact", "uid": "wm_chen@openim", "ticket": dir_ticket},
            )
            wc_url = (await r_wc_open.json())["pageUrl"]
            wc_eid = wc_url.split("/contact/", 1)[1].split("?", 1)[0]
            r_wc = await cli.post(f"/contact/{wc_eid}/data", json={"action": "get", "initData": init_data})
            assert r_wc.status == 200
            c_wc = (await r_wc.json())["contact"]
            assert c_wc["isWecom"] is True
            assert c_wc["wecomInfo"]["company"] == "星辰科技"
            assert c_wc["wecomInfo"]["channelsUsername"] == "v2_060000231003channels"
            assert len(c_wc["wecomInfo"]["customInfo"]) == 2

            # 9) Contact Profile -> start_call & unsupported write rejection
            r_call = await cli.post(
                "/contact/u_wxid_alice/data",
                json={"action": "start_call", "callType": "voice", "name": "宝子", "ticket": ct_ticket},
            )
            assert r_call.status == 200
            assert len(core.calls.dialed) == 1
            assert core.calls.dialed[0]["thread_id"] == "wxid_alice"

            r_mut = await cli.post(
                "/contact/u_wxid_alice/data",
                json={"action": "set_remark", "remark": "新备注", "ticket": ct_ticket},
            )
            assert r_mut.status == 400

            # 10) Avatar endpoint ticket validation & ETag 304
            r_av_bad = await cli.get("/contact/u_wxid_alice/avatar/wxid_alice?ticket=bad")
            assert r_av_bad.status == 403
            r_av = await cli.get(f"/contact/u_wxid_alice/avatar/wxid_alice?ticket={ct_ticket}")
            assert r_av.status == 200
            assert await r_av.read() == wechat.avatar_bytes
            etag = r_av.headers["ETag"]
            r_av_304 = await cli.get(
                f"/contact/u_wxid_alice/avatar/wxid_alice?ticket={ct_ticket}",
                headers={"If-None-Match": etag},
            )
            assert r_av_304.status == 304
    finally:
        await core.reader.stop()


@pytest.mark.asyncio
async def test_telegram_commands_contacts_info_and_enriched_wx(tmp_path: Path) -> None:
    from tg_bridge.commands import CommandRouter

    db_storage = tmp_path / "account" / "db_storage"
    _build_v4_contact_db(db_storage)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, event_db_path=tmp_path / "events.db", bootstrap_from_zero=True)
    try:
        wx_contacts = watcher.get_contacts()
        wx_labels = watcher.get_contact_labels()
    finally:
        watcher._event_store.close()
        pool.close()

    wechat = _DummyWeChatClient(wx_contacts, wx_labels, [])
    core = _DummyCore(tmp_path, wechat)
    core.store.link("wxid_alice", -100999888, "宝子")
    router = CommandRouter(core)  # type: ignore[arg-type]

    def _btn_url(btn: Any) -> str:
        return str(
            getattr(btn, "url", None)
            or getattr(getattr(btn, "type", None), "url", None)
            or getattr(getattr(btn, "button", None), "url", None)
            or ""
        )

    # /contacts & /txl open Directory Mini App
    res_c = await router.handle_command(text="/contacts", chat_id=123456, sender_id=123456, is_private=True)
    assert res_c is not None and "通讯录" in res_c
    assert "startapp=d_main" in _btn_url(core.bot.sent[-1]["buttons"][0][0])

    res_txl = await router.handle_command(text="/txl groups", chat_id=123456, sender_id=123456, is_private=True)
    assert res_txl is not None
    assert "startapp=d_groups" in _btn_url(core.bot.sent[-1]["buttons"][0][0])

    # /info in bound direct chat opens Contact Profile Mini App
    res_info = await router.handle_command(text="/info", chat_id=-100999888, sender_id=123456, is_private=False)
    assert res_info is not None and "好友资料" in res_info
    assert "startapp=c_u_wxid_alice" in _btn_url(core.bot.sent[-1]["buttons"][0][0])

    # /wx shows enriched profile fields + both 好友资料 and 朋友圈 buttons
    res_wx = await router.handle_command(text="/wx", chat_id=-100999888, sender_id=123456, is_private=False)
    assert res_wx is not None
    for expected_piece in ("宝子", "Alice", "alice_wx", "女", "四川 成都", "保持热爱，奔赴山海", "老同学，住在高新区", "通过扫一扫添加", "2020-12-04", "家人、工作伙伴"):
        assert expected_piece in res_wx
    btn_urls = [_btn_url(b) for b in core.bot.sent[-1]["buttons"][0]]
    assert any("startapp=c_u_wxid_alice" in u for u in btn_urls)
    assert any("startapp=m_" in u for u in btn_urls)

    await core.reader.stop()


@pytest.mark.asyncio
async def test_basic_group_open_chat_resolves_telegram_invite_jump_url(tmp_path: Path) -> None:
    """Basic Groups (`-4...`) must resolve a cached `https://t.me/+...` invite link for Mini App & `/open` jumps."""
    from types import SimpleNamespace

    from aiohttp.test_utils import TestClient, TestServer
    from telethon.tl import functions, types

    from tg_bridge.commands import CommandRouter
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store

    class _FakeUserClient:
        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def __call__(self, req: Any) -> Any:
            self.calls.append(req)
            if isinstance(req, functions.messages.GetFullChatRequest):
                if req.chat_id == 4123456789:
                    return SimpleNamespace(
                        full_chat=SimpleNamespace(
                            exported_invite=SimpleNamespace(link="https://t.me/+existingBasicInvite", revoked=False)
                        )
                    )
                if req.chat_id == 4987654321:
                    return SimpleNamespace(
                        full_chat=SimpleNamespace(
                            exported_invite=SimpleNamespace(link="https://t.me/+revokedOld", revoked=True)
                        )
                    )
            if isinstance(req, functions.messages.ExportChatInviteRequest):
                assert isinstance(req.peer, types.InputPeerChat)
                assert req.peer.chat_id == 4987654321
                return SimpleNamespace(link="http://t.me/+freshExportedInvite")
            raise AssertionError(f"Unexpected Telethon RPC: {req!r}")

        async def get_input_entity(self, entity: Any) -> Any:
            return entity

    db_storage = tmp_path / "account" / "db_storage"
    _build_v4_contact_db(db_storage)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, event_db_path=tmp_path / "events.db", bootstrap_from_zero=True)
    try:
        wx_contacts = watcher.get_contacts()
        wx_labels = watcher.get_contact_labels()
    finally:
        watcher._event_store.close()
        pool.close()

    wechat = _DummyWeChatClient(wx_contacts, wx_labels, [])
    fake_user = _FakeUserClient()
    fake_bot = _DummyBot()
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123456:TEST_BOT_TOKEN",
        data_dir=tmp_path,
        web_app_url="https://wx.example.com",
        web_app_name="wxapp",
    )
    store = Store(tmp_path / "bridge_basic.db")
    store.owner = 123456
    store.set("self_wxid", "wxid_self")
    store.link("wxid_alice", -4123456789, "宝子")
    store.link("wxid_bob", -4987654321, "鲍勃")
    store.link("wxid_vendor", -1001234567890, "业务-王经理")
    store.map_message(-1001234567890, "bot", 77, "wxid_vendor", "wxm_1", "svr_1")

    core = BridgeCore(cfg, store, wechat, fake_bot, user=fake_user, user_authorized=True)  # type: ignore[arg-type]
    core._contacts = {c["wxid"]: dict(c) for c in wx_contacts}
    core._bot_username_cache = "my_wx_bot"
    init_data = _make_tg_init_data(cfg.tg_bot_token, user_id=123456)

    try:
        # 1) Direct unit check on BridgeCore.resolve_chat_jump_url
        # 1a) Basic group with existing invite link -> cached on second call
        u1 = await core.resolve_chat_jump_url(-4123456789, 0, wx_thread="wxid_alice")
        assert u1 == "https://t.me/+existingBasicInvite"
        calls_after_first = len(fake_user.calls)
        u1_cached = await core.resolve_chat_jump_url(-4123456789, 0, wx_thread="wxid_alice")
        assert u1_cached == "https://t.me/+existingBasicInvite"
        assert len(fake_user.calls) == calls_after_first

        # 1b) Basic group with revoked invite -> exports new link & normalizes http:// -> https://
        u2 = await core.resolve_chat_jump_url(-4987654321, 0, wx_thread="wxid_bob")
        assert u2 == "https://t.me/+freshExportedInvite"

        # 1c) Supergroup uses latest msgmap message ID
        u3 = await core.resolve_chat_jump_url(-1001234567890, 0, wx_thread="wxid_vendor")
        assert u3 == "https://t.me/c/1234567890/77"

        # 2) Contact Profile & Directory Mini App `open_chat` return the Basic Group invite URL
        async with TestClient(TestServer(core.reader.app)) as cli:
            r_ct = await cli.post(
                "/contact/u_wxid_alice/data",
                json={"action": "open_chat", "name": "宝子", "initData": init_data},
            )
            assert r_ct.status == 200
            ct_json = await r_ct.json()
            assert ct_json["chatUrl"] == "https://t.me/+existingBasicInvite"
            assert "正在打开" in ct_json["message"]

            r_dir = await cli.post(
                "/directory/main/data",
                json={"action": "open_chat", "wxId": "wxid_bob", "name": "鲍勃", "initData": init_data},
            )
            assert r_dir.status == 200
            dir_json = await r_dir.json()
            assert dir_json["chatUrl"] == "https://t.me/+freshExportedInvite"

        # 3) `/open wxid_alice` attaches the direct jump URL button for Basic Groups
        router = CommandRouter(core)
        res_open = await router.handle_command(text="/open wxid_alice", chat_id=123456, sender_id=123456, is_private=True)
        assert res_open is not None and "会话已就绪" in res_open
        btn = fake_bot.sent[-1]["buttons"][0][0]
        btn_url = str(
            getattr(btn, "url", None)
            or getattr(getattr(btn, "type", None), "url", None)
            or getattr(getattr(btn, "button", None), "url", None)
            or ""
        )
        assert btn_url == "https://t.me/+existingBasicInvite"

        # 4) Migration invalidates cached invite link for the old Basic Group ID
        core.handle_chat_migration(-4123456789, -100999888777)
        assert core._chat_invite_links.get(-4123456789) is None
    finally:
        await core.reader.stop()
        store.close()


def test_friend_moments_album_empty_state_explains_local_cache_scope(tmp_path: Path) -> None:
    """When a friend has 0 posts in local `SnsTimeLine`, `list_moments(author=...)` returns an informative notice."""
    from wechat_box.sns.manager import SnsManager

    db_storage = tmp_path / "account" / "db_storage"
    sns_path = db_storage / "sns" / "sns.db"
    sns_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(sns_path)
    conn.execute("CREATE TABLE SnsTimeLine (tid INTEGER PRIMARY KEY, user_name TEXT, content TEXT)")
    conn.execute(
        "INSERT INTO SnsTimeLine VALUES (10001, 'wxid_other', '<TimelineObject><id>10001</id><username>wxid_other</username><createTime>1700000000</createTime><contentDesc>hello</contentDesc></TimelineObject>')"
    )
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage)
    sns = SnsManager(pool, self_wxid_fn=lambda: "wxid_self")
    try:
        page = sns.list_moments(author="wxid_dongying", limit=12)
        assert page["items"] == []
        assert "本地" in page["notice"] and "时间线" in page["notice"]

        # Pinned-only sub-query should NOT emit the empty-album notice
        pinned_page = sns.list_moments(author="wxid_dongying", pinned=True, limit=20)
        assert pinned_page["items"] == []
        assert pinned_page["notice"] == ""
    finally:
        pool.close()


