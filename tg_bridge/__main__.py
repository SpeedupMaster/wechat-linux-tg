"""CLI entrypoint (`python -m tg_bridge`) for the Telethon MTProto WeChat bridge."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from typing import Any

from telethon import TelegramClient, events
from telethon.tl import types

from .calls import CALL_CALLBACK_PREFIX
from .client import WeChatdClient
from .commands import UI_CALLBACK_PREFIX
from .core import (
    ALBUM_RETRY_CALLBACK_PREFIX,
    FRIEND_REQ_CALLBACK_PREFIX,
    MEDIA_FETCH_CALLBACK_PREFIX,
    PAY_CALLBACK_PREFIX,
    VOICE_STT_CALLBACK_PREFIX,
    BridgeConfig,
    BridgeCore,
    load_config,
    parse_proxy_url,
)
from .login import NUMPAD_PREFIX, RELAY_NUMPAD_PREFIX, WX_AUTH_CALLBACK_PREFIX
from .store import Store
from .tgtransfer import download_file_fast
from .utils.tg_helpers import extract_topic_and_reply

log = logging.getLogger("tg_bridge")


def _configure_logging(level: str) -> None:
    resolved = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=resolved,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    if resolved >= logging.INFO:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


async def run_bridge(config: BridgeConfig) -> None:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(config.resolved_db_path)

    proxy = parse_proxy_url(config.tg_proxy) if config.tg_proxy else None
    bot = TelegramClient(
        str(config.bot_session_path),
        config.tg_api_id,
        config.tg_api_hash,
        proxy=proxy,
        entity_cache_limit=1000,
    )
    user = TelegramClient(
        str(config.user_session_path),
        config.tg_api_id,
        config.tg_api_hash,
        proxy=proxy,
        entity_cache_limit=1000,
    )
    relay: TelegramClient | None = None
    if config.call_relay_enabled:
        relay = TelegramClient(
            str(config.relay_session_path),
            config.tg_api_id,
            config.tg_api_hash,
            proxy=proxy,
            entity_cache_limit=1000,
        )

    wechat = WeChatdClient(
        uds_path=config.wechatd_sock if not config.wechatd_url else None,
        base_url=config.wechatd_url or None,
        token=config.wechatd_token,
        token_file=config.wechatd_token_file,
        staging_dir=config.wechatd_staging_dir,
    )

    await bot.start(bot_token=config.tg_bot_token)
    bot_me = await bot.get_me()
    await user.connect()
    user_authorized = bool(await user.is_user_authorized())
    relay_authorized = False
    if relay is not None:
        await relay.connect()
        relay_authorized = bool(await relay.is_user_authorized())
    else:
        log.info("TG relay call bridge disabled via CALL_RELAY_ENABLED=0; skipping relay session connect")

    core = BridgeCore(
        config=config,
        store=store,
        wechat=wechat,
        bot=bot,
        user=user,
        relay=relay,
        user_authorized=user_authorized,
        relay_authorized=relay_authorized,
    )

    # Arm one-time security pairing code when no owner is bound yet
    if store.owner is None:
        core.start_pairing(bot_username=str(getattr(bot_me, "username", "") or ""))
    elif not user_authorized:
        log.warning(
            "Telegram user session is not authorized yet. Send `/login tg` or `/login tg qr` to your bot in private chat."
        )

    if relay_authorized:
        try:
            await core.calls.ensure_driver_ready()
        except Exception as exc:
            log.warning("Relay call driver warmup failed on startup: %s", exc)

    # Register scoped `/` command menus for private chat & groups/forums (best-effort)
    try:
        await core.register_bot_commands()
    except Exception as exc:
        log.warning("Bot command registration failed on startup: %s", exc)

    # Start optional localhost web reader / video embed player / Moments Mini App when WEB_APP_URL is configured
    if core.reader.enabled:
        await core.reader.start()

    # Re-schedule TTL auto-cleanup for any pending Moments notices from before restart
    core.moments.resume_notice_cleanups()

    # Pre-warm contacts cache (best-effort)
    try:
        await core.refresh_contacts()
    except Exception as exc:
        log.warning("Initial contact cache warmup failed on startup: %s", exc)

    async def _answer_callback(event: Any, toast: str = "", *, alert: bool = False) -> None:
        with contextlib.suppress(Exception):
            await event.answer(toast, alert=alert)

    @bot.on(events.InlineQuery())
    async def _on_bot_inline_query(event: events.InlineQuery.Event) -> None:
        await core.on_bot_inline_query(event)

    async def _deliver_login_callback_update(
        flow: Any,
        event: events.CallbackQuery.Event,
        text: str | None,
        buttons: Any,
    ) -> None:
        if text is None or flow.session.stage == "qr":
            return
        if not getattr(flow, "last_callback_deleted_source", False):
            try:
                await event.edit(text, buttons=buttons, parse_mode="html")
                flow.session.prompt_msg_id = int(event.message_id)
                return
            except Exception:
                log.debug("Login callback edit failed; falling back to send_message", exc_info=True)
        sent = await bot.send_message(event.chat_id, text, buttons=buttons, parse_mode="html")
        flow.session.prompt_msg_id = getattr(sent, "id", None) if flow.active else None

    @bot.on(events.CallbackQuery(pattern=rf"^{NUMPAD_PREFIX}"))
    async def _on_login_numpad(event: events.CallbackQuery.Event) -> None:
        toast = ""
        text: str | None = None
        buttons: Any = None
        try:
            text, buttons = await core.tg_login.handle_callback(event.data, sender_id=event.sender_id)
            if core.tg_login.session.stage == "done":
                core.user_authorized = True
        except Exception as exc:
            log.exception("Login numpad callback failed")
            toast = f"⚠️ 登录操作失败：{str(exc)[:40]}"
        finally:
            await _answer_callback(event, toast)
        await _deliver_login_callback_update(core.tg_login, event, text, buttons)

    @bot.on(events.CallbackQuery(pattern=rf"^{RELAY_NUMPAD_PREFIX}"))
    async def _on_relay_login_numpad(event: events.CallbackQuery.Event) -> None:
        if not core.relay_enabled:
            await _answer_callback(event, "⚠️ TG 小号通话已关闭（CALL_RELAY_ENABLED=0）", alert=True)
            return
        toast = ""
        text: str | None = None
        buttons: Any = None
        try:
            text, buttons = await core.relay_login.handle_callback(event.data, sender_id=event.sender_id)
            if core.relay_login.session.stage == "done":
                core.relay_authorized = True
        except Exception as exc:
            log.exception("Relay login numpad callback failed")
            toast = f"⚠️ 辅助号登录失败：{str(exc)[:40]}"
        finally:
            await _answer_callback(event, toast)
        await _deliver_login_callback_update(core.relay_login, event, text, buttons)

    @bot.on(events.CallbackQuery(pattern=rf"^{CALL_CALLBACK_PREFIX}"))
    async def _on_call_control(event: events.CallbackQuery.Event) -> None:
        toast, alert = "", False
        try:
            res = await core.calls.handle_callback(
                event.data,
                sender_id=event.sender_id,
                chat_id=int(event.chat_id),
                msg_id=int(event.message_id),
            )
            toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
        except Exception as exc:
            log.exception("Call control callback failed")
            toast, alert = f"⚠️ 通话控制失败：{str(exc)[:40]}", True
        finally:
            await _answer_callback(event, toast, alert=alert)

    @bot.on(events.CallbackQuery(pattern=rf"^{PAY_CALLBACK_PREFIX}"))
    async def _on_pay_claim(event: events.CallbackQuery.Event) -> None:
        toast, alert = "", False
        try:
            res = await core.handle_pay_callback(
                event.data,
                sender_id=event.sender_id,
                chat_id=int(event.chat_id),
                msg_id=int(event.message_id),
            )
            toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
        except Exception as exc:
            log.exception("Payment claim callback failed")
            toast, alert = f"⚠️ 收款操作失败：{str(exc)[:40]}", True
        finally:
            await _answer_callback(event, toast, alert=alert)

    @bot.on(events.CallbackQuery(pattern=rf"^{UI_CALLBACK_PREFIX}"))
    async def _on_ui_picker(event: events.CallbackQuery.Event) -> None:
        toast, alert = "", False
        try:
            res = await core.commands.handle_ui_callback(
                event.data,
                sender_id=event.sender_id,
                chat_id=int(event.chat_id),
                msg_id=int(event.message_id),
            )
            toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
        except Exception as exc:
            log.exception("UI picker callback failed")
            toast, alert = f"⚠️ 面板操作失败：{str(exc)[:40]}", True
        finally:
            await _answer_callback(event, toast, alert=alert)

    @bot.on(events.CallbackQuery(pattern=rf"^{WX_AUTH_CALLBACK_PREFIX}"))
    async def _on_wx_auth_control(event: events.CallbackQuery.Event) -> None:
        toast, alert = "", False
        try:
            res = await core.wx_login.handle_callback(
                event.data,
                sender_id=event.sender_id,
                chat_id=int(event.chat_id),
                msg_id=int(event.message_id),
            )
            toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
        except Exception as exc:
            log.exception("WeChat auth callback failed")
            toast, alert = f"⚠️ 微信登录控制失败：{str(exc)[:40]}", True
        finally:
            await _answer_callback(event, toast, alert=alert)

    @bot.on(events.CallbackQuery(pattern=rf"^{ALBUM_RETRY_CALLBACK_PREFIX}"))
    async def _on_album_retry(event: events.CallbackQuery.Event) -> None:
        toast, alert = "", False
        try:
            res = await core.handle_album_retry_callback(
                event.data,
                sender_id=event.sender_id,
                chat_id=int(event.chat_id),
                msg_id=int(event.message_id),
            )
            toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
        except Exception as exc:
            log.exception("Album retry callback failed")
            toast, alert = f"⚠️ 相册重试失败：{str(exc)[:40]}", True
        finally:
            await _answer_callback(event, toast, alert=alert)

    @bot.on(events.CallbackQuery(pattern=rf"^{VOICE_STT_CALLBACK_PREFIX}"))
    async def _on_voice_stt(event: events.CallbackQuery.Event) -> None:
        toast, alert = "", False
        try:
            res = await core.handle_voice_stt_callback(
                event.data,
                sender_id=event.sender_id,
                chat_id=int(event.chat_id),
                msg_id=int(event.message_id),
            )
            toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
        except Exception as exc:
            log.exception("Voice STT callback failed")
            toast, alert = f"⚠️ 语音转文字失败：{str(exc)[:40]}", True
        finally:
            await _answer_callback(event, toast, alert=alert)

    @bot.on(events.CallbackQuery(pattern=rf"^{MEDIA_FETCH_CALLBACK_PREFIX}"))
    async def _on_media_fetch(event: events.CallbackQuery.Event) -> None:
        toast, alert = "", False
        try:
            res = await core.handle_media_fetch_callback(
                event.data,
                sender_id=event.sender_id,
                chat_id=int(event.chat_id),
                msg_id=int(event.message_id),
            )
            toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
        except Exception as exc:
            log.exception("Media fetch callback failed")
            toast, alert = f"⚠️ 媒体回传失败：{str(exc)[:40]}", True
        finally:
            await _answer_callback(event, toast, alert=alert)

    @bot.on(events.CallbackQuery(pattern=rf"^{FRIEND_REQ_CALLBACK_PREFIX}"))
    async def _on_friend_req(event: events.CallbackQuery.Event) -> None:
        toast, alert = "", False
        try:
            res = await core.handle_friend_request_callback(
                event.data,
                sender_id=event.sender_id,
                chat_id=int(event.chat_id),
                msg_id=int(event.message_id),
            )
            toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
        except Exception as exc:
            log.exception("Friend request callback failed")
            toast, alert = f"⚠️ 好友申请操作失败：{str(exc)[:40]}", True
        finally:
            await _answer_callback(event, toast, alert=alert)

    async def _extract_reply_media_for_addsticker(event: Any) -> tuple[bytes | None, str]:
        with contextlib.suppress(Exception):
            replied = await event.get_reply_message()
            if replied is None:
                return None, ""
            if (
                getattr(replied, "sticker", None) is not None
                or getattr(replied, "photo", None) is not None
                or getattr(replied, "document", None) is not None
            ):
                mime = str(getattr(getattr(replied, "file", None), "mime_type", "") or "")
                raw = bytes(
                    await download_file_fast(
                        bot,
                        replied,
                        workers=config.transfer_parallel_connections,
                        part_size=config.transfer_part_size_bytes,
                    )
                )
                return raw, mime
        return None, ""

    def _handle_migration_service_message(message: Any, chat_id: int) -> bool:
        action = getattr(message, "action", None)
        if action is None:
            return False
        if isinstance(action, types.MessageActionChatMigrateTo) and getattr(action, "channel_id", None):
            core.handle_chat_migration(chat_id, int(f"-100{action.channel_id}"))
            return True
        if isinstance(action, types.MessageActionChannelMigrateFrom) and getattr(action, "chat_id", None):
            core.handle_chat_migration(-abs(int(action.chat_id)), chat_id)
            return True
        if isinstance(action, types.MessageActionChatEditTitle):
            edited_title = str(getattr(action, "title", "") or "").strip()
            if edited_title:
                core.note_telegram_title_edited(chat_id, edited_title, topic_id=0)
            return True
        if isinstance(action, types.MessageActionTopicEdit):
            edited_title = getattr(action, "title", None)
            if isinstance(edited_title, str) and edited_title.strip():
                t_id, _ = extract_topic_and_reply(message)
                if t_id == 0:
                    msg_id = int(getattr(message, "id", 0) or 0)
                    if msg_id > 0 and core.store.thread_for_topic(chat_id, msg_id) is not None:
                        t_id = msg_id
                if t_id > 0:
                    core.note_telegram_title_edited(chat_id, edited_title.strip(), topic_id=t_id)
            return True
        return False

    @bot.on(events.NewMessage())
    async def _on_bot_message(event: events.NewMessage.Event) -> None:
        if _handle_migration_service_message(event.message, int(event.chat_id)):
            return

        raw_text = (event.raw_text or "").strip()
        if event.is_private and core.tg_login.session.stage == "password" and raw_text and not raw_text.startswith("/"):
            reply_text, buttons = await core.tg_login.handle_password_message(
                raw_text,
                sender_id=event.sender_id,
                delete_message=event.delete,
            )
            if core.tg_login.session.stage == "done":
                core.user_authorized = True
            sent = await bot.send_message(event.chat_id, reply_text, buttons=buttons, parse_mode="html")
            if core.tg_login.active:
                core.tg_login.session.prompt_msg_id = getattr(sent, "id", None)
            return

        if event.is_private and core.relay_login.session.stage == "password" and raw_text and not raw_text.startswith("/"):
            reply_text, buttons = await core.relay_login.handle_password_message(
                raw_text,
                sender_id=event.sender_id,
                delete_message=event.delete,
            )
            if core.relay_login.session.stage == "done":
                core.relay_authorized = True
            sent = await bot.send_message(event.chat_id, reply_text, buttons=buttons, parse_mode="html")
            if core.relay_login.active:
                core.relay_login.session.prompt_msg_id = getattr(sent, "id", None)
            return

        if event.is_private and raw_text and not raw_text.startswith("/"):
            if await core.handle_private_friend_remark_input(
                sender_id=event.sender_id,
                chat_id=int(event.chat_id),
                text=raw_text,
            ):
                return

        is_forwarded = getattr(event.message, "fwd_from", None) is not None
        if not is_forwarded and raw_text.startswith("/") and not raw_text.startswith("//"):
            topic_id, reply_msg_id = extract_topic_and_reply(event.message)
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

            reply_media_bytes: bytes | None = None
            reply_media_mime = ""
            if cmd_token == "/addsticker" and reply_msg_id:
                cached = core._recent_stickers.get((int(event.chat_id), int(reply_msg_id)))
                if cached is None:
                    reply_media_bytes, reply_media_mime = await _extract_reply_media_for_addsticker(event)

            chat = await event.get_chat()
            await core.commands.handle_command(
                text=raw_text,
                chat_id=int(event.chat_id),
                sender_id=int(event.sender_id or 0),
                topic_id=topic_id,
                is_private=bool(event.is_private),
                is_forum=bool(getattr(chat, "forum", False)),
                cmd_msg_id=int(event.message.id),
                reply_to_msg_id=reply_msg_id,
                reply_media_bytes=reply_media_bytes,
                reply_media_mime=reply_media_mime,
            )
            return

        if not event.is_private:
            tg_chat_id = int(event.chat_id)
            topic_id_chk, _ = extract_topic_and_reply(event.message)
            if core.user_ready and -1000000000000 < tg_chat_id < 0 and topic_id_chk == 0:
                return
            await core.handle_telethon_outgoing_event(event, via_bot=True)

    @user.on(events.NewMessage(outgoing=True))
    async def _on_user_outgoing(event: events.NewMessage.Event) -> None:
        if _handle_migration_service_message(event.message, int(event.chat_id)):
            return
        if event.is_private:
            return
        raw_text = (event.raw_text or "").strip()
        is_forwarded = getattr(event.message, "fwd_from", None) is not None
        if not is_forwarded and raw_text.startswith("/") and not raw_text.startswith("//"):
            cmd_token = raw_text.split(maxsplit=1)[0].split("@", 1)[0].lower()
            if cmd_token in ("/recall", "/revoke"):
                topic_id, reply_msg_id = extract_topic_and_reply(event.message)
                await core.handle_recall_command(
                    tg_chat=int(event.chat_id),
                    cmd_msg_id=int(event.message.id),
                    tg_topic=topic_id,
                    reply_to_msg_id=reply_msg_id,
                    side="user",
                )
            elif cmd_token == "/pat":
                topic_id, reply_msg_id = extract_topic_and_reply(event.message)
                await core.handle_pat_command(
                    tg_chat=int(event.chat_id),
                    cmd_msg_id=int(event.message.id),
                    tg_topic=topic_id,
                    reply_to_msg_id=reply_msg_id,
                    side="user",
                )
            elif cmd_token in ("/moments", "/pyq"):
                topic_id, reply_msg_id = extract_topic_and_reply(event.message)
                parts = raw_text.split(maxsplit=1)
                arg = parts[1].strip() if len(parts) > 1 else ""
                await core.moments.handle_command(
                    arg=arg,
                    chat_id=int(event.chat_id),
                    topic_id=topic_id,
                    is_private=False,
                    reply_to_msg_id=reply_msg_id,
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

    @user.on(events.MessageEdited(outgoing=True))
    async def _on_user_edited(event: events.MessageEdited.Event) -> None:
        if event.is_private:
            return
        await core.handle_telethon_edit_event(event, via_bot=False)

    @bot.on(events.MessageEdited())
    async def _on_bot_edited(event: events.MessageEdited.Event) -> None:
        if event.is_private:
            return
        tg_chat_id = int(event.chat_id)
        topic_id_chk, _ = extract_topic_and_reply(event.message)
        if core.user_ready and -1000000000000 < tg_chat_id < 0 and topic_id_chk == 0:
            return
        await core.handle_telethon_edit_event(event, via_bot=True)

    async def _dispatch_reaction_update(upd: Any) -> None:
        if not isinstance(upd, types.UpdateMessageReactions):
            return
        peer = getattr(upd, "peer", None)
        msg_id = int(getattr(upd, "msg_id", 0) or 0)
        if peer is None or msg_id <= 0:
            return
        from telethon import utils as tl_utils

        try:
            tg_chat = int(tl_utils.get_peer_id(peer))
        except Exception:
            return
        reactions_obj = getattr(upd, "reactions", None)
        recent = getattr(reactions_obj, "recent_reactions", None) or []
        for r_item in recent:
            r_val = getattr(r_item, "reaction", None)
            emoticon = str(getattr(r_val, "emoticon", "") or "")
            if emoticon == "👋":
                p_id = getattr(r_item, "peer_id", None)
                try:
                    actor_id = int(tl_utils.get_peer_id(p_id)) if p_id is not None else core.store.owner
                except Exception:
                    actor_id = core.store.owner
                await core.handle_tg_reaction(
                    tg_chat=tg_chat,
                    tg_msg_id=msg_id,
                    emoji=emoticon,
                    sender_id=actor_id,
                )
                return

    @user.on(events.Raw(types.UpdateMessageReactions))
    async def _on_user_reaction(upd: Any) -> None:
        await _dispatch_reaction_update(upd)

    @bot.on(events.Raw(types.UpdateMessageReactions))
    async def _on_bot_reaction(upd: Any) -> None:
        await _dispatch_reaction_update(upd)

    @user.on(events.Raw((types.UpdateNewMessage, types.UpdateNewChannelMessage)))
    async def _on_user_raw_service(upd: Any) -> None:
        core.handle_telethon_raw_service_update(upd)

    @bot.on(events.Raw((types.UpdateNewMessage, types.UpdateNewChannelMessage)))
    async def _on_bot_raw_service(upd: Any) -> None:
        core.handle_telethon_raw_service_update(upd)

    stop_ev = asyncio.Event()

    def _request_stop() -> None:
        stop_ev.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)

    sse_task = asyncio.create_task(core.run_sse_loop(), name="wechatd-sse")
    outbox_task = asyncio.create_task(core.run_outbox_loop(), name="tg-outbox")
    title_poll_task = asyncio.create_task(core.run_unnamed_group_poll_loop(), name="unnamed-group-poll")
    memory_hygiene_task = asyncio.create_task(core.run_memory_hygiene_loop(), name="memory-hygiene")
    log.info("tg-bridge started (mode=%s, db=%s)", core.mode, config.resolved_db_path)

    try:
        await stop_ev.wait()
    finally:
        log.info("Shutting down tg-bridge...")
        await core.stop()
        for t in (sse_task, outbox_task, title_poll_task, memory_hygiene_task):
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        await wechat.close()
        if relay is not None:
            with contextlib.suppress(Exception):
                await relay.disconnect()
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
