"""CLI entrypoint (`python -m tg_bridge`) for the Telethon MTProto WeChat bridge."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from typing import Any

from telethon import TelegramClient, events

from .client import WeChatdClient
from .core import PAY_CALLBACK_PREFIX, BridgeConfig, BridgeCore, load_config, parse_proxy_url
from .login import NUMPAD_PREFIX
from .store import Store

log = logging.getLogger("tg_bridge")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


async def run_bridge(config: BridgeConfig) -> None:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(config.resolved_db_path)

    proxy = parse_proxy_url(config.tg_proxy) if config.tg_proxy else None
    bot = TelegramClient(
        str(config.bot_session_path),
        config.tg_api_id,
        config.tg_api_hash,
        proxy=proxy,
    )
    user = TelegramClient(
        str(config.user_session_path),
        config.tg_api_id,
        config.tg_api_hash,
        proxy=proxy,
    )

    wechat = WeChatdClient(
        uds_path=config.wechatd_sock if not config.wechatd_url else None,
        base_url=config.wechatd_url or None,
        token=config.wechatd_token,
        token_file=config.wechatd_token_file,
        staging_dir=config.wechatd_staging_dir,
    )

    await bot.start(bot_token=config.tg_bot_token)
    await user.connect()
    user_authorized = bool(await user.is_user_authorized())
    if not user_authorized:
        log.warning(
            "Telegram user session is not authorized yet. Send `/login tg` to your bot in private chat to sign in via inline numpad."
        )

    core = BridgeCore(
        config=config,
        store=store,
        wechat=wechat,
        bot=bot,
        user=user,
        user_authorized=user_authorized,
    )

    # Pre-warm contacts cache (best-effort)
    with contextlib.suppress(Exception):
        await core.refresh_contacts()

    @bot.on(events.CallbackQuery(pattern=rf"^{NUMPAD_PREFIX}"))
    async def _on_login_numpad(event: events.CallbackQuery.Event) -> None:
        text, buttons = await core.tg_login.handle_callback(event.data, sender_id=event.sender_id)
        if core.tg_login.session.stage == "done":
            core.user_authorized = True
        with contextlib.suppress(Exception):
            await event.answer()
        with contextlib.suppress(Exception):
            await event.edit(text, buttons=buttons, parse_mode="html")

    @bot.on(events.CallbackQuery(pattern=rf"^{PAY_CALLBACK_PREFIX}"))
    async def _on_pay_claim(event: events.CallbackQuery.Event) -> None:
        res = await core.handle_pay_callback(
            event.data,
            sender_id=event.sender_id,
            chat_id=int(event.chat_id),
            msg_id=int(event.message_id),
        )
        with contextlib.suppress(Exception):
            await event.answer(str(res.get("toast") or ""), alert=bool(res.get("alert")))

    def _extract_topic_and_reply(message: Any) -> tuple[int, int | None]:
        reply_hdr = getattr(message, "reply_to", None)
        topic_id = 0
        reply_msg_id: int | None = None
        if reply_hdr is not None:
            if getattr(reply_hdr, "forum_topic", False):
                topic_id = int(
                    getattr(reply_hdr, "reply_to_top_id", None)
                    or getattr(reply_hdr, "reply_to_msg_id", 0)
                    or 0
                )
                raw_reply = getattr(reply_hdr, "reply_to_msg_id", None)
                if raw_reply and int(raw_reply) != topic_id:
                    reply_msg_id = int(raw_reply)
            else:
                raw_reply = getattr(reply_hdr, "reply_to_msg_id", None)
                if raw_reply:
                    reply_msg_id = int(raw_reply)
        return topic_id, reply_msg_id

    @bot.on(events.NewMessage())
    async def _on_bot_message(event: events.NewMessage.Event) -> None:
        raw_text = (event.raw_text or "").strip()
        if event.is_private and core.tg_login.session.stage == "password" and raw_text and not raw_text.startswith("/"):
            reply_text, buttons = await core.tg_login.handle_password_message(
                raw_text,
                sender_id=event.sender_id,
                delete_message=event.delete,
            )
            if core.tg_login.session.stage == "done":
                core.user_authorized = True
            await bot.send_message(event.chat_id, reply_text, buttons=buttons, parse_mode="html")
            return

        if raw_text.startswith("/"):
            topic_id, reply_msg_id = _extract_topic_and_reply(event.message)
            cmd_token = raw_text.split(maxsplit=1)[0].split("@", 1)[0].lower()
            if not event.is_private and cmd_token in ("/recall", "/revoke"):
                owner = core.store.owner
                if owner is not None and event.sender_id is not None and int(event.sender_id) == int(owner):
                    await core.handle_recall_command(
                        tg_chat=int(event.chat_id),
                        cmd_msg_id=int(event.message.id),
                        tg_topic=topic_id,
                        reply_to_msg_id=reply_msg_id,
                        side="bot" if not core.user_ready else "user",
                    )
                return

            chat = await event.get_chat()
            await core.commands.handle_command(
                text=raw_text,
                chat_id=int(event.chat_id),
                sender_id=int(event.sender_id or 0),
                topic_id=topic_id,
                is_private=bool(event.is_private),
                is_forum=bool(getattr(chat, "forum", False)),
            )
            return

        if not event.is_private:
            await core.handle_telethon_outgoing_event(event, via_bot=True)

    @user.on(events.NewMessage(outgoing=True))
    async def _on_user_outgoing(event: events.NewMessage.Event) -> None:
        if event.is_private:
            return
        raw_text = (event.raw_text or "").strip()
        if raw_text.startswith("/"):
            cmd_token = raw_text.split(maxsplit=1)[0].split("@", 1)[0].lower()
            if cmd_token in ("/recall", "/revoke"):
                topic_id, reply_msg_id = _extract_topic_and_reply(event.message)
                await core.handle_recall_command(
                    tg_chat=int(event.chat_id),
                    cmd_msg_id=int(event.message.id),
                    tg_topic=topic_id,
                    reply_to_msg_id=reply_msg_id,
                    side="user",
                )
            return
        await core.handle_telethon_outgoing_event(event)

    @user.on(events.MessageDeleted())
    async def _on_user_deleted(event: events.MessageDeleted.Event) -> None:
        await core.handle_tg_delete(
            getattr(event, "deleted_ids", None) or [],
            chat_id=getattr(event, "chat_id", None),
            side="user",
        )

    @bot.on(events.MessageDeleted())
    async def _on_bot_deleted(event: events.MessageDeleted.Event) -> None:
        await core.handle_tg_delete(
            getattr(event, "deleted_ids", None) or [],
            chat_id=getattr(event, "chat_id", None),
            side="bot" if not core.user_ready else "user",
        )

    stop_ev = asyncio.Event()

    def _request_stop() -> None:
        stop_ev.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)

    sse_task = asyncio.create_task(core.run_sse_loop(), name="wechatd-sse")
    outbox_task = asyncio.create_task(core.run_outbox_loop(), name="tg-outbox")
    log.info("tg-bridge started (mode=%s, db=%s)", core.mode, config.resolved_db_path)

    try:
        await stop_ev.wait()
    finally:
        log.info("Shutting down tg-bridge...")
        await core.stop()
        for t in (sse_task, outbox_task):
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        await wechat.close()
        with contextlib.suppress(Exception):
            await user.disconnect()
        with contextlib.suppress(Exception):
            await bot.disconnect()
        store.close()


def main() -> int:
    try:
        config = load_config()
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    _configure_logging(config.log_level)
    try:
        asyncio.run(run_bridge(config))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
