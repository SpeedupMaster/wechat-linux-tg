from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tg_bridge.config import BridgeConfig, load_config
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store


def test_compose_yaml_relaxes_api_id_and_api_hash_while_requiring_bot_token() -> None:
    compose_text = (Path(__file__).resolve().parents[1] / "compose.yaml").read_text(encoding="utf-8")
    assert "TG_API_ID: ${TG_API_ID:-}" in compose_text
    assert "TG_API_HASH: ${TG_API_HASH:-}" in compose_text
    assert "TG_BOT_TOKEN: ${TG_BOT_TOKEN:?TG_BOT_TOKEN is required}" in compose_text


def test_load_config_auto_detects_bot_only_and_mtproto_and_rejects_partial_credentials(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    example_toml = repo / "config.example.toml"

    # 1. Pure Bot-only (compose.yaml passes empty strings for unset TG_API_ID / TG_API_HASH)
    cfg_bot = load_config(
        env={"TG_API_ID": "", "TG_API_HASH": "", "TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=example_toml,
    )
    assert cfg_bot.bot_only is True
    assert cfg_bot.tg_transport == "bot_api"
    assert cfg_bot.tg_api_id == 0
    assert cfg_bot.tg_api_hash == ""
    assert cfg_bot.bridge_mode == "topics"
    assert cfg_bot.bot_api_base_url == "https://api.telegram.org"
    assert cfg_bot.bot_api_max_upload_mb == 50

    # 2. Full MTProto credentials with config.example.toml (`mode = "auto"` -> `"groups"`)
    cfg_mtp = load_config(
        env={"TG_API_ID": "12345", "TG_API_HASH": "abcdef012345", "TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=example_toml,
    )
    assert cfg_mtp.bot_only is False
    assert cfg_mtp.tg_transport == "mtproto"
    assert cfg_mtp.tg_api_id == 12345
    assert cfg_mtp.bridge_mode == "groups"

    # 3. Partial credentials under auto mode must fail closed instead of silently dropping user client
    with pytest.raises(ValueError, match="TG_API_ID.*TG_API_HASH"):
        load_config(
            env={"TG_API_ID": "12345", "TG_API_HASH": "", "TG_BOT_TOKEN": "123456:ABCDEF"},
            dotenv_path=None,
            toml_path=example_toml,
        )
    with pytest.raises(ValueError, match="TG_API_ID.*TG_API_HASH"):
        load_config(
            env={"TG_API_ID": "", "TG_API_HASH": "abcdef", "TG_BOT_TOKEN": "123456:ABCDEF"},
            dotenv_path=None,
            toml_path=example_toml,
        )
    with pytest.raises(ValueError, match="TG_BOT_TOKEN"):
        load_config(
            env={"TG_API_ID": "", "TG_API_HASH": "", "TG_BOT_TOKEN": ""},
            dotenv_path=None,
            toml_path=example_toml,
        )

    # 4. Explicit [telegram] TOML overrides: forced bot_api, custom Local Bot API URL, 2000 MB cap
    custom_toml = tmp_path / "custom.toml"
    custom_toml.write_text(
        '[telegram]\ntransport = "bot_api"\nbot_api_base_url = "http://127.0.0.1:8081/"\nbot_api_max_upload_mb = 2000\n',
        encoding="utf-8",
    )
    cfg_forced = load_config(
        env={"TG_API_ID": "12345", "TG_API_HASH": "abcdef", "TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=custom_toml,
    )
    assert cfg_forced.bot_only is True
    assert cfg_forced.bot_api_base_url == "http://127.0.0.1:8081"
    assert cfg_forced.bot_api_max_upload_mb == 2000

    # Invalid transport / URL / upload cap
    bad_url_toml = tmp_path / "bad_url.toml"
    bad_url_toml.write_text('[telegram]\nbot_api_base_url = "ftp://example.com"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="bot_api_base_url"):
        load_config(env={"TG_BOT_TOKEN": "1:A"}, dotenv_path=None, toml_path=bad_url_toml)

    bad_cap_toml = tmp_path / "bad_cap.toml"
    bad_cap_toml.write_text("[telegram]\nbot_api_max_upload_mb = 2500\n", encoding="utf-8")
    with pytest.raises(ValueError, match="bot_api_max_upload_mb"):
        load_config(env={"TG_BOT_TOKEN": "1:A"}, dotenv_path=None, toml_path=bad_cap_toml)


def test_bot_only_startup_persists_topics_mode_across_mtproto_upgrade_and_wires_sticker_api_url(
    tmp_path: Path,
) -> None:
    repo = Path(__file__).resolve().parents[1]
    example_toml = repo / "config.example.toml"
    db_path = tmp_path / "upgrade.db"

    # Phase 1: User deploys with only TG_BOT_TOKEN
    cfg1 = load_config(
        env={"TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=example_toml,
    )
    cfg1.data_dir = tmp_path
    cfg1.db_path = db_path
    cfg1.bot_api_base_url = "http://127.0.0.1:8081"

    store1 = Store(db_path)
    try:
        assert store1.get("mode") is None
        core1 = BridgeCore(cfg1, store1, wechat=SimpleNamespace(), bot=SimpleNamespace())  # type: ignore[arg-type]
        assert core1.mode == "topics"
        assert store1.get("mode") == "topics"
        assert core1.sticker_packs._base_url == "http://127.0.0.1:8081"
    finally:
        store1.close()

    # Phase 2: User later adds TG_API_ID + TG_API_HASH to .env and restarts on the same bridge.db
    cfg2 = load_config(
        env={"TG_API_ID": "99999", "TG_API_HASH": "hash999", "TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=example_toml,
    )
    assert cfg2.bot_only is False
    assert cfg2.bridge_mode == "groups"
    cfg2.data_dir = tmp_path
    cfg2.db_path = db_path

    store2 = Store(db_path)
    try:
        core2 = BridgeCore(cfg2, store2, wechat=SimpleNamespace(), bot=SimpleNamespace())  # type: ignore[arg-type]
        assert core2.mode == "topics", "Upgrading from bot_only to MTProto must preserve persisted topics mode"
    finally:
        store2.close()

    # Phase 3: An existing DB explicitly set to "groups" before bot_only is not overwritten
    legacy_db = tmp_path / "legacy_groups.db"
    store3 = Store(legacy_db)
    try:
        store3.set_mode("groups")
        cfg3 = BridgeConfig(
            tg_api_id=0,
            tg_api_hash="",
            tg_bot_token="1:A",
            tg_transport="bot_api",
            bridge_mode="topics",
            data_dir=tmp_path,
            db_path=legacy_db,
        )
        core3 = BridgeCore(cfg3, store3, wechat=SimpleNamespace(), bot=SimpleNamespace())  # type: ignore[arg-type]
        assert core3.mode == "groups"
    finally:
        store3.close()
