"""Right-aligned user-owned Telegram card delivery (`_send_as_user_guarded` & Bot Inline Mode).

Ported from `wechat-telegram-bridge` to allow outgoing WeChat cards (merged chat histories,
phone-sent red packets & transfers, and outgoing audio/video call cards) to appear on the
right side as the owner's own Telegram messages without echoing back into WeChat.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from telethon import errors, utils
from telethon.extensions import html as tg_html
from telethon.tl import functions, types

from .forwards import extract_tg_media_uid, extract_tg_msg_date, strip_html_plain
from .utils.tg_helpers import (
    _rewind_file_arg,
    chunk_html_utf16,
    is_photo_rejected_error,
    utf16_len_of_html,
)

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)


def _extract_entity_urls(msg: Any) -> set[str]:
    urls: set[str] = set()
    for ent in getattr(msg, "entities", None) or ():
        u = getattr(ent, "url", None)
        if isinstance(u, str) and u.strip():
            urls.add(u.strip())
    return urls


def _extract_first_button_url(buttons: Any) -> str:
    if not buttons or not buttons[0]:
        return ""
    b0 = buttons[0][0]
    return str(getattr(getattr(b0, "type", None), "url", None) or getattr(b0, "url", None) or "")


def serialize_inline_msg_id(msg_id: Any) -> str:
    """Serialize Telethon `InputBotInlineMessageID[64]` to compact JSON, or '' if unsupported."""
    if isinstance(msg_id, types.InputBotInlineMessageID64):
        return json.dumps(
            {
                "v": 64,
                "dc_id": int(msg_id.dc_id),
                "owner_id": int(msg_id.owner_id),
                "id": int(msg_id.id),
                "access_hash": int(msg_id.access_hash),
            },
            separators=(",", ":"),
        )
    if isinstance(msg_id, types.InputBotInlineMessageID):
        return json.dumps(
            {
                "v": 32,
                "dc_id": int(msg_id.dc_id),
                "id": int(msg_id.id),
                "access_hash": int(msg_id.access_hash),
            },
            separators=(",", ":"),
        )
    return ""


def deserialize_inline_msg_id(raw: str | None) -> Any | None:
    """Deserialize compact JSON back to Telethon `InputBotInlineMessageID[64]`."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    try:
        ver = int(obj.get("v") or 0)
        if ver == 64:
            return types.InputBotInlineMessageID64(
                dc_id=int(obj["dc_id"]),
                owner_id=int(obj["owner_id"]),
                id=int(obj["id"]),
                access_hash=int(obj["access_hash"]),
            )
        if ver == 32:
            return types.InputBotInlineMessageID(
                dc_id=int(obj["dc_id"]),
                id=int(obj["id"]),
                access_hash=int(obj["access_hash"]),
            )
    except (KeyError, TypeError, ValueError):
        return None
    return None


class UserCardsMixin:
    """Guarded `user` client right-aligned card sending & Bot Inline Mode responder for `BridgeCore`."""

    def _can_send_as_user(self, *, need_file: bool = False) -> bool:
        user_client = getattr(self, "user", None)
        if not getattr(self, "user_ready", False) or user_client is None:
            return False
        if need_file:
            return hasattr(user_client, "send_file")
        return hasattr(user_client, "send_message")

    def _remember_self_sent_user_msg(self: BridgeCore, chat_id: int, msg_id: int) -> None:
        now = time.monotonic()
        exp = now + 120.0
        while self._self_sent_user_msgs:
            oldest = next(iter(self._self_sent_user_msgs))
            if self._self_sent_user_msgs[oldest] <= now or len(self._self_sent_user_msgs) >= 1000:
                self._self_sent_user_msgs.pop(oldest, None)
            else:
                break
        key = (int(chat_id), int(msg_id))
        self._self_sent_user_msgs[key] = exp
        self._self_sent_user_msgs.move_to_end(key)
        self._claim_tg_msg(int(chat_id), int(msg_id))

    def _remember_self_edited_user_msg(self: BridgeCore, chat_id: int, msg_id: int) -> None:
        now = time.monotonic()
        exp = now + 60.0
        while self._self_edited_user_msgs:
            oldest = next(iter(self._self_edited_user_msgs))
            if self._self_edited_user_msgs[oldest] <= now or len(self._self_edited_user_msgs) >= 500:
                self._self_edited_user_msgs.pop(oldest, None)
            else:
                break
        key = (int(chat_id), int(msg_id))
        self._self_edited_user_msgs[key] = exp
        self._self_edited_user_msgs.move_to_end(key)

    def _consume_self_edited_user_msg(self: BridgeCore, chat_id: int, msg_id: int) -> bool:
        key = (int(chat_id), int(msg_id))
        exp = self._self_edited_user_msgs.pop(key, None)
        return exp is not None and exp > time.monotonic()

    def _consume_self_sent_user_msg(self: BridgeCore, chat_id: int, msg: Any) -> bool:
        """Return True if `msg` is a bridge-authored outgoing `user` message that must not loop back to WeChat."""
        cid = int(chat_id)
        now = time.monotonic()
        msg_id = getattr(msg, "id", None)
        if msg_id is not None:
            key = (cid, int(msg_id))
            exp = self._self_sent_user_msgs.get(key)
            if exp is not None:
                if exp > now:
                    return True
                self._self_sent_user_msgs.pop(key, None)

        pending = self._pending_self_user_sends.get(cid)
        if not pending or getattr(msg, "fwd_from", None) is not None:
            return False
        pending[:] = [p for p in pending if p["expires"] > now]
        if not pending:
            self._pending_self_user_sends.pop(cid, None)
            return False

        raw_media = getattr(msg, "media", None)
        has_media = raw_media is not None and not isinstance(
            raw_media,
            (types.MessageMediaWebPage, types.MessageMediaEmpty),
        )
        if not has_media:
            has_media = any(
                getattr(msg, attr, None) is not None
                for attr in ("photo", "document", "video", "voice", "sticker", "geo", "venue")
            )
        raw_text = str(getattr(msg, "message", None) or getattr(msg, "raw_text", None) or "")
        plain = strip_html_plain(raw_text)
        urls = _extract_entity_urls(msg)

        for idx, entry in enumerate(pending):
            if entry["has_media"] != has_media:
                continue
            url = entry["url"]
            is_album = bool(entry.get("is_album"))
            matched = (
                (bool(url) and (url in urls or url in raw_text))
                or plain == entry["plain"]
                or raw_text.strip() == entry["plain"]
                or (is_album and plain == "")
            )
            if matched:
                rem = int(entry.get("remaining", 1)) - 1
                if rem <= 0:
                    pending.pop(idx)
                else:
                    entry["remaining"] = rem
                if not pending:
                    self._pending_self_user_sends.pop(cid, None)
                if msg_id is not None:
                    self._remember_self_sent_user_msg(cid, int(msg_id))
                return True
        return False

    async def _send_as_user_guarded(
        self: BridgeCore,
        chat_id: int,
        send_factory: Callable[[], Awaitable[Any]],
        *,
        has_media: bool,
        html_text: str = "",
        url: str = "",
        expected_count: int = 1,
    ) -> Any:
        """Send via `self.user` while suppressing any concurrent/late `UpdateNewMessage` self-echo."""
        cid = int(chat_id)
        cnt = max(1, int(expected_count))
        entry = {
            "has_media": bool(has_media),
            "plain": strip_html_plain(html_text),
            "url": (url or "").strip(),
            "remaining": cnt,
            "is_album": cnt > 1,
            "expires": time.monotonic() + 30.0,
        }
        queue = self._pending_self_user_sends.setdefault(cid, [])
        queue.append(entry)
        try:
            sent = await send_factory()
        finally:
            if entry in queue:
                queue.remove(entry)
            if not queue and self._pending_self_user_sends.get(cid) is queue:
                self._pending_self_user_sends.pop(cid, None)
        if isinstance(sent, list):
            for item in sent:
                item_id = getattr(item, "id", None)
                if item_id is not None:
                    self._remember_self_sent_user_msg(cid, int(item_id))
        else:
            sent_id = getattr(sent, "id", None)
            if sent_id is not None:
                self._remember_self_sent_user_msg(cid, int(sent_id))
        return sent

    def _resolve_user_reply_target(
        self: BridgeCore,
        *,
        thread_id: str,
        tg_chat: int,
        tg_topic: int = 0,
        quote: dict[str, Any] | None = None,
        bot_reply_to: int | None = None,
        bot_quote_mapped: bool = False,
    ) -> tuple[int | None, bool]:
        """Resolve `(reply_to, quote_mapped)` in `self.user`'s message-ID space.

        Supergroups and Forum groups share message IDs between `bot` and `user`, while Basic Groups
        (`-1000000000000 < tg_chat < 0`) have distinct message-ID spaces per account.
        """
        if int(tg_chat) < -1000000000000:
            return bot_reply_to, bot_quote_mapped
        if quote and (quote.get("svr_id") or quote.get("msg_uid")):
            q_uid = str(quote.get("msg_uid") or "").strip() or None
            q_svr = str(quote.get("svr_id") or "").strip() or None
            if q_uid and q_svr:
                self.store.backfill_wx_server(thread_id, q_uid, q_svr)
            hit = self.store.tg_for_wx(thread_id, q_uid, q_svr, side="user", tg_chat=tg_chat)
            if hit:
                return int(hit[1]), True
        if tg_topic > 0:
            return int(tg_topic), False
        return None, False

    async def _send_user_html_chunked(
        self: BridgeCore,
        chat_id: int,
        rendered_html: str,
        *,
        reply_to: int | None = None,
        silent: bool = True,
        link_preview: bool = False,
        max_units: int = 3800,
    ) -> Any:
        """Send HTML text via `self.user` (splitting > `max_units` UTF-16 units) with self-echo guard on every chunk."""
        chunks = chunk_html_utf16(rendered_html, max_units=max_units)
        if not chunks:
            chunks = [rendered_html]

        first_kw: dict[str, Any] = {
            "parse_mode": "html",
            "silent": bool(silent),
            "link_preview": bool(link_preview),
        }
        if reply_to is not None:
            first_kw["reply_to"] = int(reply_to)

        first_sent = await self._send_as_user_guarded(
            chat_id,
            lambda: self.user.send_message(chat_id, chunks[0], **first_kw),
            has_media=False,
            html_text=chunks[0],
        )
        first_id = getattr(first_sent, "id", None)
        for chunk in chunks[1:]:
            follow_kw: dict[str, Any] = {
                "parse_mode": "html",
                "silent": True,
                "link_preview": bool(link_preview),
            }
            if first_id is not None:
                follow_kw["reply_to"] = int(first_id)
            elif reply_to is not None:
                follow_kw["reply_to"] = int(reply_to)
            await self._send_as_user_guarded(
                chat_id,
                lambda c=chunk, kw=follow_kw: self.user.send_message(chat_id, c, **kw),
                has_media=False,
                html_text=chunk,
            )
        return first_sent

    async def _send_user_media_with_safe_caption(
        self: BridgeCore,
        chat_id: int,
        file_arg: Any,
        *,
        caption: str | None = None,
        max_caption_units: int = 1024,
        max_body_units: int = 3800,
        force_document: bool = False,
        reply_to: int | None = None,
        silent: bool = True,
        **extra_kw: Any,
    ) -> Any:
        """Send media/album via `self.user` with caption-limit splitting, photo fallback & self-echo guard."""
        expected_count = len(file_arg) if isinstance(file_arg, list) else 1
        base_kw: dict[str, Any] = {
            "parse_mode": "html",
            "force_document": bool(force_document),
            "silent": bool(silent),
            **extra_kw,
        }
        if reply_to is not None:
            base_kw["reply_to"] = int(reply_to)

        async def _send_file_once(cap_val: str | None) -> Any:
            try:
                return await self._send_as_user_guarded(
                    chat_id,
                    lambda: self.user.send_file(chat_id, file_arg, caption=cap_val, **base_kw),
                    has_media=True,
                    html_text=cap_val or "",
                    expected_count=expected_count,
                )
            except Exception as exc:
                if base_kw.get("force_document", False) or not is_photo_rejected_error(exc):
                    raise
                _rewind_file_arg(file_arg)
                fb_kw = {**base_kw, "force_document": True}
                return await self._send_as_user_guarded(
                    chat_id,
                    lambda: self.user.send_file(chat_id, file_arg, caption=cap_val, **fb_kw),
                    has_media=True,
                    html_text=cap_val or "",
                    expected_count=expected_count,
                )

        if not caption or utf16_len_of_html(caption) <= max_caption_units:
            return await _send_file_once(caption)

        sent = await _send_file_once(None)
        primary = sent[0] if isinstance(sent, list) and sent else sent
        follow_reply = getattr(primary, "id", None) or reply_to
        await self._send_user_html_chunked(
            chat_id,
            caption,
            reply_to=int(follow_reply) if follow_reply is not None else None,
            silent=True,
            max_units=max_body_units,
        )
        return sent

    async def on_bot_inline_query(self: BridgeCore, event: Any) -> None:
        """Answer internal one-shot inline queries issued by `self.user` for right-aligned cards with buttons."""
        now = time.monotonic()
        stale = [k for k, v in self._inline_cards.items() if float(v.get("expires") or 0) < now]
        for k in stale:
            self._inline_cards.pop(k, None)

        owner = self.store.owner
        sender_id = getattr(event, "sender_id", None)
        if not owner or sender_id is None or int(sender_id) != int(owner):
            log.info(
                "Ignored inline card query due to owner mismatch: owner=%s sender_id=%s",
                owner,
                sender_id,
            )
            with contextlib.suppress(Exception):
                await event.answer([], cache_time=0, private=True)
            return

        tok = str(getattr(event, "text", None) or "").strip()
        # Keep token in `_inline_cards` until `_send_user_inline_card`'s `finally:` cleans it up so
        # duplicate or retried Telegram inline queries still receive the card instead of empty `[]`.
        payload = self._inline_cards.get(tok) if tok else None
        if not payload:
            log.info("Inline card query token not found: tok=%r pending=%d", tok[:24], len(self._inline_cards))
            with contextlib.suppress(Exception):
                await event.answer([], cache_time=0, private=True)
            return

        try:
            builder = event.builder
            if payload.get("photo") is not None:
                res = await builder.photo(
                    payload["photo"],
                    id=tok,
                    text=payload.get("caption") or "",
                    parse_mode="html",
                    buttons=payload.get("buttons"),
                )
            else:
                res = await builder.article(
                    title=payload.get("title") or "微信卡片",
                    id=tok,
                    text=payload.get("caption") or "",
                    parse_mode="html",
                    link_preview=False,
                    buttons=payload.get("buttons"),
                )
            await event.answer([res], cache_time=0, private=True)
            payload["_answered"] = True
        except Exception as exc:
            log.warning("Could not answer inline card query: %s", exc)

    async def on_bot_inline_send(self: BridgeCore, update: Any) -> None:
        """Capture `InputBotInlineMessageID` from `UpdateBotInlineSend` (`/setinlinefeedback`) for in-place edits."""
        targets = self._inline_card_targets
        if not targets:
            return
        now = time.monotonic()
        for k in [k for k, v in targets.items() if float(v[1]) < now]:
            targets.pop(k, None)
        owner = self.store.owner
        uid = getattr(update, "user_id", None)
        if owner and uid is not None and int(uid) != int(owner):
            return
        tok = str(getattr(update, "id", "") or getattr(update, "query", "") or "").strip()
        if not tok:
            return
        entry = targets.pop(tok, None)
        if not entry:
            return
        card_id, _ = entry
        serialized = serialize_inline_msg_id(getattr(update, "msg_id", None))
        if not serialized or not card_id:
            return
        self._captured_inline_msgs[card_id] = (serialized, now + 120.0)
        self.store.update_pay_card(card_id, inline_msg_json=serialized)

    def _consume_captured_inline_msg(self: BridgeCore, card_id: str) -> str:
        if not card_id:
            return ""
        now = time.monotonic()
        for k in [k for k, v in self._captured_inline_msgs.items() if float(v[1]) < now]:
            self._captured_inline_msgs.pop(k, None)
        entry = self._captured_inline_msgs.pop(card_id, None)
        return entry[0] if entry else ""

    async def _edit_inline_card_msg(
        self: BridgeCore,
        inline_msg_id: Any,
        *,
        card_png: bytes | None = None,
        caption_html: str = "",
        buttons: Any = None,
        chat_hint: int = 0,
        file_name: str = "card.png",
        raise_transient: bool = False,
    ) -> bool:
        """Edit a right-aligned `via @bot` inline card (photo + buttons, or text/buttons) in place."""
        bot = self.bot
        if bot is None or inline_msg_id is None or not callable(bot):
            return False
        builder = getattr(bot, "build_reply_markup", None)
        reply_markup = builder(buttons) if (buttons is not None and callable(builder)) else buttons
        media_tl = None
        if card_png is not None:
            input_photo = await self._upload_bot_inline_photo(card_png, chat_hint, file_name=file_name)
            if input_photo is None:
                return False
            media_tl = types.InputMediaPhoto(id=input_photo)
        msg_text: str | None = None
        msg_entities = None
        if card_png is not None or caption_html:
            plain, ents = tg_html.parse(caption_html or "")
            msg_text = plain or ""
            msg_entities = ents or None
        req = functions.messages.EditInlineBotMessageRequest(
            id=inline_msg_id,
            media=media_tl,
            message=msg_text,
            entities=msg_entities,
            reply_markup=reply_markup,
        )
        try:
            await bot(req)
            return True
        except errors.MessageNotModifiedError:
            return True
        except Exception as exc:
            if raise_transient:
                from .utils.tg_helpers import is_transient_error

                if is_transient_error(exc):
                    raise
            log.debug("Could not edit inline card message: %s", exc)
            return False

    async def _upload_bot_inline_photo(
        self: BridgeCore,
        card_png: bytes,
        chat_id: int,
        *,
        file_name: str = "card.png",
    ) -> types.InputPhoto | None:
        """Upload `card_png` via `self.bot` into an `InputPhoto` suitable for `InputBotInlineResultPhoto`."""
        bot = self.bot
        if bot is None or not hasattr(bot, "upload_file") or not hasattr(bot, "get_input_entity") or not callable(bot):
            return None
        try:
            uploaded = await bot.upload_file(card_png, file_name=file_name)
        except Exception as exc:
            log.info("Could not upload card photo for inline result: %s", exc)
            return None

        media = types.InputMediaUploadedPhoto(file=uploaded)
        peers: list[Any] = []
        for target in (chat_id, self.store.owner):
            if not target:
                continue
            with contextlib.suppress(Exception):
                peers.append(await bot.get_input_entity(target))
        peers.append(types.InputPeerSelf())

        seen_keys: set[tuple[Any, ...]] = set()
        for peer in peers:
            key = (
                type(peer),
                getattr(peer, "user_id", None),
                getattr(peer, "chat_id", None),
                getattr(peer, "channel_id", None),
            )
            if key in seen_keys:
                continue
            seen_keys.add(key)
            try:
                res = await bot(functions.messages.UploadMediaRequest(peer=peer, media=media))
                photo = getattr(res, "photo", None)
                if photo is not None:
                    return utils.get_input_photo(photo)
            except Exception as exc:
                log.debug("UploadMediaRequest failed on peer %s: %s", type(peer).__name__, exc)
        return None

    async def _send_user_inline_card(
        self: BridgeCore,
        chat_id: int,
        *,
        card_png: bytes | None,
        caption_html: str,
        buttons: list[list[Any]],
        title: str,
        reply_to: int | None,
        silent: bool,
        file_name: str = "card.png",
        pay_card_id: str = "",
    ) -> tuple[bool, Any | None]:
        """Post a right-aligned user-owned card with inline buttons via Bot Inline Mode (`via @bot`).

        Returns `(True, sent_msg)` when Telegram accepted the inline send, or `(False, None)` to fall back.
        """
        user_client = getattr(self, "user", None)
        if not getattr(self, "user_ready", False) or user_client is None or not hasattr(user_client, "inline_query") or not buttons:
            return False, None

        bot_uname = await self._get_bot_username()
        bot_peer = bot_uname or getattr(self._bot_entity, "username", None)
        if not bot_peer:
            return False, None

        input_photo: types.InputPhoto | None = None
        if card_png is not None:
            input_photo = await self._upload_bot_inline_photo(card_png, chat_id, file_name=file_name)
            if input_photo is None:
                return False, None

        tok = f"card:{secrets.token_urlsafe(12)}"
        self._inline_cards[tok] = {
            "photo": input_photo,
            "caption": caption_html,
            "buttons": buttons,
            "title": title or "微信卡片",
            "expires": time.monotonic() + 60.0,
        }
        if pay_card_id:
            self._inline_card_targets[tok] = (pay_card_id, time.monotonic() + 120.0)
        try:
            results = None
            for _attempt in range(2):
                results = await user_client.inline_query(bot_peer, tok, entity=chat_id)
                if results:
                    break
                if _attempt == 0:
                    await asyncio.sleep(0.25)
            if not results:
                answered = bool((self._inline_cards.get(tok) or {}).get("_answered"))
                log.info(
                    "Inline card query returned no results (bot_answered=%s); falling back to direct user send",
                    answered,
                )
                return False, None
            sent = await self._send_as_user_guarded(
                chat_id,
                lambda: results[0].click(chat_id, reply_to=reply_to, silent=silent),
                has_media=input_photo is not None,
                html_text=caption_html,
                url=_extract_first_button_url(buttons),
            )
            return True, sent
        except errors.BotInlineDisabledError:
            if not self._inline_disabled_logged:
                self._inline_disabled_logged = True
                log.warning(
                    "Telegram bot @%s does not have inline mode enabled (/setinline in @BotFather); "
                    "falling back to direct user-sent cards",
                    bot_peer,
                )
            return False, None
        except errors.ChatSendInlineForbiddenError:
            log.info("Chat %s forbids inline bot messages; falling back to direct user send", chat_id)
            return False, None
        except Exception as exc:
            log.info("Inline card send failed (%s); falling back to direct user send", exc)
            return False, None
        finally:
            self._inline_cards.pop(tok, None)

    def _record_user_card_msg(
        self: BridgeCore,
        sent_msg: Any,
        *,
        tg_chat: int,
        thread_id: str,
        msg_uid: str | None,
        svr_id: str | None,
        sender_name: str = "我",
        snippet_text: str = "",
    ) -> None:
        """Record message mapping & forward index for a right-aligned card sent via `self.user`."""
        tg_msg_id = getattr(sent_msg, "id", None)
        if tg_msg_id is None:
            return
        mid = int(tg_msg_id)
        tg_date = extract_tg_msg_date(sent_msg)
        media_uid = extract_tg_media_uid(sent_msg)
        raw_plain = getattr(sent_msg, "message", None)
        if not isinstance(raw_plain, str) or not raw_plain:
            raw_plain = getattr(sent_msg, "raw_text", None)
        text_hash = self.store.normalize_fwd_text_hash(raw_plain) if isinstance(raw_plain, str) else ""

        with self.store._tx():
            self.store.map_message(tg_chat, "user", mid, thread_id, msg_uid, svr_id)
            if int(tg_chat) < -1000000000000:
                self.store.map_message(tg_chat, "bot", mid, thread_id, msg_uid, svr_id)
            if tg_date > 0 and (media_uid or text_hash):
                self.store.index_tg_forward(
                    tg_chat,
                    "user",
                    mid,
                    tg_date=tg_date,
                    sender_kind="user",
                    media_uid=media_uid,
                    text_hash=text_hash,
                    wx_thread=thread_id,
                    wx_msg=msg_uid,
                    wx_server=svr_id,
                )

        if snippet_text or sender_name:
            self._remember_snippet_for_side(tg_chat, "user", mid, sender_name, snippet_text)

        if tg_date > 0 and (media_uid or text_hash):
            self._flush_pending_basic_group_mirrors(
                tg_chat,
                source_side="user",
                source_msg_id=mid,
                tg_date=tg_date,
                sender_kind="user",
                media_uid=media_uid,
                text_hash=text_hash,
                wx_thread=thread_id,
                wx_msg=msg_uid,
                wx_server=svr_id,
                sender_name=sender_name,
                snippet_text=snippet_text,
            )
