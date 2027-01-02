"""Interactive actions: payment claims, voice STT, media fetch, friend requests, recall, pat, edit-replace & addsticker."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import secrets
import shutil
import tempfile
import time
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from telethon import Button
from telethon import errors as tg_errors
from telethon.tl import functions

from .cards import render_red_packet_card, render_transfer_card
from .client import TargetMismatchError, WeChatdError
from .formatting import escape_html, fetch_link_cover_photo, format_pat, format_red_packet, format_transfer
from .forwards import extract_tg_fwd_info
from .inbound.handlers import STREAM_MEDIA_THRESHOLD_BYTES
from .media import (
    MediaConversionError,
    format_human_bytes,
    normalize_image_bytes_and_filename,
    normalize_image_file_in_place,
    probe_image_dimensions,
    should_send_image_as_document,
)
from .sticker_packs import StickerPackError, parse_addsticker_args
from .stt import (
    STTError,
    STTProvider,
    normalize_stt_provider_name,
    prepare_audio_for_stt,
    resolve_stt_provider,
)
from .tgtransfer import upload_file_fast
from .user_cards import deserialize_inline_msg_id
from .utils.tg_helpers import (
    chunk_text_utf16,
    extract_topic_and_reply,
    is_photo_rejected_error,
    is_transient_error,
    utf16_len_of_html,
)

log = logging.getLogger(__name__)


class ActionsMixin:
    """Interactive Telegram callbacks, commands, recalls, pats, edits & read-sync composed into `BridgeCore`."""

    # --- manual /addsticker command ---------------------------------------
    async def handle_addsticker_command(
        self,
        *,
        arg: str = "",
        tg_chat: int,
        cmd_msg_id: int = 0,
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        reply_media_bytes: bytes | None = None,
        reply_media_mime: str = "",
    ) -> dict[str, Any]:
        """Collect a replied WeChat or Telegram sticker/image into a Telegram Sticker Pack."""
        reply_target = cmd_msg_id if cmd_msg_id > 0 else (tg_topic if tg_topic > 0 else None)
        kw_reply: dict[str, Any] = {"parse_mode": "html"}
        if reply_target:
            kw_reply["reply_to"] = reply_target

        owner = self.store.owner
        if owner is None:
            await self.bot.send_message(tg_chat, "⚠️ 尚未绑定主人账号，请先私聊机器人完成登录。", **kw_reply)
            return {"status": "no_owner"}

        effective_reply = (
            int(reply_to_msg_id)
            if (reply_to_msg_id is not None and int(reply_to_msg_id) > 0 and int(reply_to_msg_id) != int(tg_topic))
            else None
        )
        if not effective_reply and reply_media_bytes is None:
            await self.bot.send_message(
                tg_chat,
                "请<b>回复</b>要收藏的表情或图片消息，再发送 <code>/addsticker [包名] [Emoji]</code>。",
                **kw_reply,
            )
            return {"status": "no_reply"}

        try:
            alias, emoji = parse_addsticker_args(arg)
        except ValueError:
            await self.bot.send_message(tg_chat, "⚠️ 该贴纸包名称为系统保留别名，请换一个名称。", **kw_reply)
            return {"status": "reserved_alias"}

        raw_bytes = reply_media_bytes
        mime = reply_media_mime
        if raw_bytes is None and effective_reply is not None:
            cached = self._recent_stickers.get((int(tg_chat), effective_reply))
            if cached is not None:
                raw_bytes, mime = cached
            else:
                entry = self.store.wx_entry_for_tg(tg_chat, effective_reply, side="bot") or self.store.wx_entry_for_tg(
                    tg_chat, effective_reply, side="user"
                )
                if entry and entry[1]:
                    with contextlib.suppress(WeChatdError):
                        raw_bytes, mime = await self.wechat.download_media(str(entry[1]), tier="full")

        if not raw_bytes:
            await self.bot.send_message(tg_chat, "⚠️ 未能读取被回复消息的表情或图片内容。", **kw_reply)
            return {"status": "no_media"}

        try:
            bot_me = await self._ensure_bot_identity()
            bot_username = str(getattr(bot_me, "username", "") or "bot")
            res = await self.sticker_packs.collect_sticker(
                owner_id=int(owner),
                bot_username=bot_username,
                raw_bytes=raw_bytes,
                mime=mime,
                kind="manual",
                alias=alias,
                emoji=emoji,
                title_prefix=self.config.sticker_pack_title_prefix,
                default_emoji=self.config.sticker_pack_emoji,
                is_auto=False,
            )
        except ValueError:
            await self.bot.send_message(tg_chat, "⚠️ 该贴纸包名称为系统保留别名，请换一个名称。", **kw_reply)
            return {"status": "reserved_alias"}
        except (StickerPackError, MediaConversionError) as exc:
            await self.bot.send_message(
                tg_chat,
                f"❌ 收藏贴纸失败：<code>{escape_html(str(exc))}</code>",
                **kw_reply,
            )
            return {"status": "error", "message": str(exc)}

        title = escape_html(str(res.get("title") or "微信表情收藏"))
        url = str(res.get("url") or "")
        count = int(res.get("count") or 1)
        used_emoji = escape_html(str(res.get("emoji") or "😊"))
        if res.get("status") == "duplicate":
            text = f"ℹ️ 这张表情已在贴纸包 <b>{title}</b> 中（共 <code>{count}</code> 张，{used_emoji}）"
        else:
            text = f"✅ 已收藏到贴纸包 <b>{title}</b>（第 <code>{count}</code> 张，{used_emoji}）"
        if url:
            kw_reply["buttons"] = [[Button.url("📦 打开贴纸包", url)]]
        await self.bot.send_message(tg_chat, text, **kw_reply)
        return res

    # --- voice STT (`[📝 转文字]`) ----------------------------------------
    def _remember_voice_header(self, tg_chat: int, tg_msg_id: int, header_html: str) -> None:
        key = (int(tg_chat), int(tg_msg_id))
        self._voice_headers[key] = header_html

    async def _recover_voice_header_html(self, tg_chat: int, tg_msg_id: int) -> str:
        get_fn = getattr(self.bot, "get_messages", None)
        if not callable(get_fn):
            return ""
        with contextlib.suppress(Exception):
            res = await get_fn(tg_chat, ids=tg_msg_id)
            msg = res[0] if isinstance(res, list) and res else res
            if msg is None:
                return ""
            raw_msg = str(getattr(msg, "message", "") or "").strip()
            if not raw_msg:
                return ""
            first_line = raw_msg.splitlines()[0].strip()
            if first_line.startswith("📝"):
                return ""
            return f"<b>{escape_html(first_line)}</b>"
        return ""

    async def _send_voice_transcript_replies(
        self,
        tg_chat: int,
        reply_to_msg_id: int,
        transcript_text: str,
    ) -> None:
        for chunk in chunk_text_utf16(transcript_text, max_units=3800):
            rendered = f"<blockquote>📝 {escape_html(chunk)}</blockquote>"
            await self.bot.send_message(
                tg_chat,
                rendered,
                reply_to=reply_to_msg_id,
                silent=True,
                parse_mode="html",
            )

    async def _apply_voice_transcript_result(
        self,
        *,
        chat_id: int,
        msg_id: int,
        header_html: str,
        tr_text: str,
    ) -> None:
        msg_key = (int(chat_id), int(msg_id))
        prev_snip = self._msg_snippets.get(msg_key)
        self._remember_snippet(int(chat_id), int(msg_id), prev_snip[0] if prev_snip else "", tr_text)

        bq = f"<blockquote>📝 {escape_html(tr_text)}</blockquote>"
        combined_html = f"{header_html}\n{bq}" if header_html else bq
        overflowed = utf16_len_of_html(combined_html) > 1024
        edit_fn = getattr(self.bot, "edit_message", None)

        if not overflowed and callable(edit_fn):
            try:
                await edit_fn(chat_id, msg_id, combined_html, buttons=None, parse_mode="html")
            except Exception as exc:
                err_u = f"{type(exc).__name__} {exc}".upper()
                if "CAPTION_TOO_LONG" in err_u or "MEDIACAPTIONTOOLONG" in err_u:
                    overflowed = True
                else:
                    log.warning("Failed to edit voice caption in-place (%s); falling back to silent reply", exc)
                    overflowed = True

        if overflowed:
            if callable(edit_fn):
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, msg_id, header_html, buttons=None, parse_mode="html")
            await self._send_voice_transcript_replies(int(chat_id), int(msg_id), tr_text)

        self._voice_headers.pop(msg_key, None)

    def _get_stt_provider(self) -> STTProvider | None:
        try:
            return resolve_stt_provider(self.config)
        except ValueError:
            return None

    def _is_voice_stt_configured(self) -> bool:
        provider = self._get_stt_provider()
        return bool(provider is not None and provider.is_configured)

    def _voice_stt_not_configured_message(self) -> str:
        raw_prov = str(getattr(self.config, "voice_stt_provider", "auto") or "auto").strip()
        try:
            prov_name = normalize_stt_provider_name(raw_prov)
        except ValueError:
            prov_name = "auto"
        if prov_name == "off":
            return "语音转文字已在配置中关闭"
        provider = self._get_stt_provider()
        if provider is not None and not provider.is_configured:
            return provider.not_configured_hint
        return "未配置语音转文字（请设置 STT_API_KEY 或 CF_ACCOUNT_ID / CF_API_TOKEN）"

    async def _transcribe_voice(
        self,
        *,
        thread_id: str,
        msg_uid: str,
        svr_id: str,
        audio_bytes: bytes | None = None,
    ) -> str:
        cache_key = (msg_uid or "").strip() or (f"{thread_id}:{svr_id}" if svr_id else "")
        if cache_key:
            cached = self._voice_transcripts.get(cache_key)
            if cached:
                return cached

        provider = self._get_stt_provider()
        if provider is None or not provider.is_configured:
            raise STTError("not_configured", self._voice_stt_not_configured_message())

        raw = audio_bytes
        if not raw:
            if not msg_uid:
                raise STTError("audio_unavailable", "找不到该语音对应的音频文件标识")
            try:
                raw, _ = await self.wechat.download_media(msg_uid, tier="full")
            except WeChatdError as exc:
                raise STTError("audio_unavailable", f"获取语音音频失败：{exc.message}") from exc
            if not raw:
                raise STTError("audio_unavailable", "语音音频尚未落盘，请稍后重试")

        prepared = await prepare_audio_for_stt(
            raw,
            pilk_module=self.pilk_module,
            ffmpeg_bin=self.ffmpeg_bin,
        )
        tr_text = await provider.transcribe(prepared, http_client=self._get_stt_http_client())
        if tr_text and cache_key:
            self._voice_transcripts[cache_key] = tr_text
        return tr_text

    def _should_auto_transcribe_voice(
        self,
        *,
        thread_id: str,
        data: dict[str, Any],
        is_group: bool,
        is_sender: bool,
    ) -> bool:
        if is_sender or not thread_id or thread_id.startswith("gh_"):
            return False
        if not self._is_voice_stt_configured():
            return False
        if not (str(data.get("msg_uid") or "").strip() or str(data.get("svr_id") or "").strip()):
            return False
        mode = str(getattr(self.config, "voice_stt_auto", "off") or "off").strip().lower()
        if mode == "all":
            return True
        if mode == "direct":
            return not is_group
        if mode == "non_muted":
            return (not is_group) or (not self._is_thread_muted(thread_id, data))
        return False

    async def _auto_transcribe_voice(
        self,
        *,
        tg_chat: int,
        tg_msg_id: int,
        thread_id: str,
        msg_uid: str,
        svr_id: str,
        header_html: str,
        audio_bytes: bytes | None = None,
    ) -> None:
        """Automatically transcribe an incoming WeChat voice note via the configured STT provider."""
        import tg_bridge.core as _core_mod

        msg_key = (int(tg_chat), int(tg_msg_id))
        fallback_buttons = (
            [[Button.inline("📝 转文字", f"{_core_mod.VOICE_STT_CALLBACK_PREFIX}run")]]
            if (self.config.voice_stt_button and self._is_voice_stt_configured())
            else None
        )
        edit_fn = getattr(self.bot, "edit_message", None)
        try:
            if self._stop_event.is_set():
                return

            tr_text = ""
            async with self._auto_stt_sem:
                if self._stop_event.is_set():
                    return
                try:
                    tr_text = await self._transcribe_voice(
                        thread_id=thread_id,
                        msg_uid=msg_uid,
                        svr_id=svr_id,
                        audio_bytes=audio_bytes,
                    )
                except STTError as exc:
                    log.info("Auto voice STT skipped/failed for %s (%s): %s", msg_uid or svr_id, exc.code, exc.message)
                    tr_text = ""
                except Exception as exc:
                    log.warning("Auto voice STT error for %s: %s", msg_uid or svr_id, exc)
                    tr_text = ""

            if tr_text:
                await self._apply_voice_transcript_result(
                    chat_id=tg_chat,
                    msg_id=tg_msg_id,
                    header_html=header_html,
                    tr_text=tr_text,
                )
                return

            if callable(edit_fn):
                with contextlib.suppress(Exception):
                    await edit_fn(tg_chat, tg_msg_id, header_html, buttons=fallback_buttons, parse_mode="html")
            if fallback_buttons is None:
                self._voice_headers.pop(msg_key, None)
        finally:
            self._stt_inflight.discard(msg_key)

    async def handle_voice_stt_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `[📝 转文字]` inline button clicks on bridged WeChat voice notes."""
        import tg_bridge.core as _core_mod

        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(_core_mod.VOICE_STT_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        from .webapp.auth import is_strict_owner

        if not is_strict_owner(self.store.owner, sender_id):
            return {"status": "forbidden", "toast": "⛔ 仅主人账号可使用语音转文字"}

        action = raw[len(_core_mod.VOICE_STT_CALLBACK_PREFIX) :].strip()
        msg_key = (int(chat_id), int(msg_id))
        if action == "busy" or msg_key in self._stt_inflight:
            return {"status": "busy", "toast": "⏳ 正在转写该语音，请稍候…"}

        if not self._is_voice_stt_configured():
            return {
                "status": "not_configured",
                "toast": f"⚠️ {self._voice_stt_not_configured_message()}",
                "alert": True,
            }

        entry = self.store.wx_entry_for_tg(int(chat_id), int(msg_id), side="bot") or self.store.wx_entry_for_tg(
            int(chat_id), int(msg_id), side="user"
        )
        if not entry:
            return {"status": "not_found", "toast": "⚠️ 找不到该语音对应的微信消息记录", "alert": True}

        thread_id, msg_uid_opt, svr_id_opt = entry
        msg_uid = str(msg_uid_opt or "")
        svr_id = str(svr_id_opt or "")
        if not thread_id or (not msg_uid and not svr_id):
            return {"status": "not_found", "toast": "⚠️ 找不到该语音对应的微信消息标识", "alert": True}

        header_html = self._voice_headers.get(msg_key)
        if header_html is None:
            header_html = await self._recover_voice_header_html(int(chat_id), int(msg_id))

        run_buttons = [[Button.inline("📝 转文字", f"{_core_mod.VOICE_STT_CALLBACK_PREFIX}run")]]
        busy_buttons = [[Button.inline("⏳ 转写中…", f"{_core_mod.VOICE_STT_CALLBACK_PREFIX}busy")]]
        edit_fn = getattr(self.bot, "edit_message", None)

        self._stt_inflight.add(msg_key)
        try:
            if callable(edit_fn):
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, msg_id, header_html, buttons=busy_buttons, parse_mode="html")

            try:
                tr_text = await self._transcribe_voice(
                    thread_id=thread_id,
                    msg_uid=msg_uid,
                    svr_id=svr_id,
                )
            except STTError as exc:
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, header_html, buttons=run_buttons, parse_mode="html")
                return {
                    "status": "error",
                    "error": exc.code,
                    "toast": f"⚠️ {exc.message}",
                    "alert": True,
                }
            except Exception as exc:
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, header_html, buttons=run_buttons, parse_mode="html")
                return {
                    "status": "error",
                    "toast": f"⚠️ 语音转文字请求失败：{exc}",
                    "alert": True,
                }

            if not tr_text:
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, header_html, buttons=run_buttons, parse_mode="html")
                return {
                    "status": "failed",
                    "toast": "⚠️ 未识别到有效语音内容",
                    "alert": False,
                }

            await self._apply_voice_transcript_result(
                chat_id=int(chat_id),
                msg_id=int(msg_id),
                header_html=header_html,
                tr_text=tr_text,
            )
            return {"status": "done", "text": tr_text, "toast": ""}
        finally:
            self._stt_inflight.discard(msg_key)

    # --- manual 1v1 red-packet & transfer claim callbacks -----------------
    def _register_pay_claim_token(
        self,
        *,
        thread_id: str,
        kind: str,
        svr_id: str,
        msg_uid: str,
        hint_texts: list[str],
        base_html: str,
        card_meta: dict[str, Any] | None = None,
    ) -> str:
        tok = secrets.token_urlsafe(9)[:12]
        record: dict[str, Any] = {
            "thread_id": thread_id,
            "kind": kind,
            "svr_id": svr_id,
            "msg_uid": msg_uid,
            "hint_texts": hint_texts[:6],
            "base_html": base_html,
            "claimed": False,
            "created_at": time.time(),
        }
        if card_meta:
            record["card_meta"] = card_meta
        self.store.set(f"pay:{tok}", json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        return tok

    async def _render_settled_pay_card(
        self, kind: str, card_meta: dict[str, Any], *, status: str = ""
    ) -> io.BytesIO | None:
        if kind == "transfer":
            eff_status = (status or "accepted").strip().lower()
            png = await asyncio.to_thread(
                render_transfer_card,
                amount_text=str(card_meta.get("amount_text") or "") or None,
                status=eff_status,
                outgoing=bool(card_meta.get("outgoing")),
                memo=str(card_meta.get("memo") or "") or None,
            )
            fname = "transfer_settled.png"
        else:
            eff_status = (status or "opened").strip().lower()
            png = await asyncio.to_thread(
                render_red_packet_card,
                title=str(card_meta.get("title") or "") or None,
                status=eff_status,
                is_group=bool(card_meta.get("is_group")),
            )
            fname = "red_packet_settled.png"
        if png is None:
            return None
        buf = io.BytesIO(png)
        buf.name = fname
        return buf

    async def _handle_message_updated(self, data: dict[str, Any]) -> None:
        """Handle passive `message.updated` events (`svr_id_assigned` & `payment_status_changed`)."""
        change = str(data.get("change") or "").strip()
        if change == "svr_id_assigned":
            self.store.backfill_wx_server(
                str(data.get("thread_id") or "").strip(),
                str(data.get("msg_uid") or "").strip() or None,
                str(data.get("svr_id") or "").strip() or None,
            )
            return
        if change != "payment_status_changed":
            return
        kind = str(data.get("kind") or "").strip().lower()
        status = str(data.get("status") or "").strip().lower()
        if kind not in ("red_packet", "transfer") or not status:
            return
        await self.sync_bridged_payment_card(
            kind=kind,
            status=status,
            thread_id=str(data.get("thread_id") or "").strip(),
            svr_id=str(data.get("svr_id") or "").strip(),
            second_svr_id=str(data.get("second_svr_id") or "").strip(),
            msg_uid=str(data.get("msg_uid") or "").strip(),
            send_id=str(data.get("send_id") or "").strip(),
            transfer_id=str(data.get("transfer_id") or "").strip(),
            is_sender=data.get("is_sender") if isinstance(data.get("is_sender"), bool) else None,
            raise_transient=True,
        )

    @staticmethod
    def _is_payment_status_transition_allowed(kind: str, current_status: str, target_status: str) -> bool:
        cur = (current_status or "").strip().lower()
        tgt = (target_status or "").strip().lower()
        if not tgt or cur == tgt:
            return False
        settled_tr = {"accepted", "accepted_delayed", "rejected", "expired", "claimed"}
        settled_rp = {"opened", "all_opened", "expired", "claimed", "settled"}
        valid_targets = settled_tr if kind == "transfer" else settled_rp
        if tgt not in valid_targets:
            return False
        unsettled = {"", "pending", "pending_delayed", "unopened"}
        if cur in unsettled:
            return True
        if kind == "red_packet" and cur in ("opened", "claimed", "settled") and tgt == "all_opened":
            return True
        return False

    async def sync_bridged_payment_card(
        self,
        *,
        kind: str,
        status: str,
        thread_id: str = "",
        svr_id: str = "",
        second_svr_id: str = "",
        msg_uid: str = "",
        send_id: str = "",
        transfer_id: str = "",
        is_sender: bool | None = None,
        raise_transient: bool = False,
        treat_already_settled_as_handled: bool = False,
    ) -> bool:
        """Refresh a bridged Telegram red-packet or transfer message in place across all 3 delivery paths.

        Paths:
        1. `via @bot` right-aligned inline card (`EditInlineBotMessageRequest` + `UploadMediaRequest`)
        2. Direct `user`-sent right-aligned card (`self.user.edit_message` with self-edit echo guard)
        3. `bot`-sent left-aligned card (`self.bot.edit_message`, removing claim buttons, with text fallback)
        """
        norm_kind = (kind or "").strip().lower()
        norm_status = (status or "").strip().lower()
        if norm_kind not in ("red_packet", "transfer") or not norm_status:
            return False

        card = self.store.find_pay_card(
            thread_id=thread_id,
            kind=norm_kind,
            svr_id=svr_id,
            second_svr_id=second_svr_id,
            msg_uid=msg_uid,
            send_id=send_id,
            transfer_id=transfer_id,
            is_sender=is_sender,
            recent_settled_sec=60.0 if treat_already_settled_as_handled else 0.0,
        )
        if card is None:
            return False

        cur_status = str(card.get("status") or "").strip().lower()
        if treat_already_settled_as_handled and (
            cur_status == norm_status
            or (norm_kind == "red_packet" and cur_status == "all_opened" and norm_status == "opened")
        ):
            return True
        if not self._is_payment_status_transition_allowed(norm_kind, cur_status, norm_status):
            return False

        card_id = str(card.get("card_id") or "")
        tg_chat = int(card.get("tg_chat") or 0)
        tg_msg_id = int(card.get("tg_msg_id") or 0)
        side = str(card.get("side") or "bot").strip().lower()
        via_inline = bool(card.get("via_inline"))
        is_image_card = bool(card.get("is_image_card"))
        card_meta = card.get("card_meta") if isinstance(card.get("card_meta"), dict) else {}
        hdr_html = str(card_meta.get("header_html") or "").strip()

        def _render_plain_html() -> str:
            raw_txt = str(card_meta.get("raw_text") or "")
            sender_nm = "" if side == "user" else str(card_meta.get("sender_name") or "")
            grp = False if side == "user" else bool(card.get("is_group"))
            snd = False if side == "user" else bool(card.get("is_sender"))
            if norm_kind == "transfer":
                return format_transfer(
                    raw_txt,
                    sender_name=sender_nm,
                    is_group=grp,
                    is_sender=snd,
                    payment={"status": norm_status},
                )
            return format_red_packet(
                raw_txt,
                sender_name=sender_nm,
                is_group=grp,
                is_sender=snd,
                payment={"status": norm_status},
            )

        settled_buf: io.BytesIO | None = None
        if is_image_card:
            settled_buf = await self._render_settled_pay_card(norm_kind, card_meta, status=norm_status)

        edited_ok = False
        inline_raw = str(card.get("inline_msg_json") or "").strip()
        if not inline_raw and card_id:
            inline_raw = self._consume_captured_inline_msg(card_id)
            if inline_raw:
                self.store.update_pay_card(card_id, inline_msg_json=inline_raw)
        inline_msg_id = deserialize_inline_msg_id(inline_raw) if inline_raw else None

        # Path 1: Right-aligned `via @bot` inline card
        if via_inline and inline_msg_id is not None:
            png_bytes = settled_buf.getvalue() if settled_buf is not None else None
            cap = hdr_html if png_bytes is not None else _render_plain_html()
            fname = "transfer_settled.png" if norm_kind == "transfer" else "red_packet_settled.png"
            edited_ok = await self._edit_inline_card_msg(
                inline_msg_id,
                card_png=png_bytes,
                caption_html=cap,
                buttons=None,
                chat_hint=tg_chat,
                file_name=fname,
                raise_transient=raise_transient,
            )

        # Path 2: Direct `user`-sent right-aligned card
        if not edited_ok and side == "user" and tg_chat and tg_msg_id:
            user_client = getattr(self, "user", None)
            if getattr(self, "user_ready", False) and user_client is not None and hasattr(user_client, "edit_message"):
                self._remember_self_edited_user_msg(tg_chat, tg_msg_id)
                try:
                    if settled_buf is not None:
                        settled_buf.seek(0)
                        await user_client.edit_message(
                            tg_chat,
                            tg_msg_id,
                            hdr_html or None,
                            file=settled_buf,
                            parse_mode="html",
                            link_preview=False,
                        )
                    else:
                        await user_client.edit_message(
                            tg_chat,
                            tg_msg_id,
                            _render_plain_html(),
                            parse_mode="html",
                            link_preview=False,
                        )
                    edited_ok = True
                except tg_errors.MessageNotModifiedError:
                    edited_ok = True
                except Exception as exc:
                    if raise_transient and is_transient_error(exc):
                        raise
                    log.debug("Could not edit user-sent payment card %s/%s: %s", tg_chat, tg_msg_id, exc)

        # Path 3: `bot`-sent left-aligned card (image with button removal, or plain text fallback)
        if not edited_ok and side != "user" and tg_chat and tg_msg_id:
            edit_fn = getattr(self.bot, "edit_message", None)
            if callable(edit_fn):
                if settled_buf is not None:
                    try:
                        settled_buf.seek(0)
                        await edit_fn(
                            tg_chat,
                            tg_msg_id,
                            hdr_html or None,
                            file=settled_buf,
                            parse_mode="html",
                            buttons=None,
                        )
                        edited_ok = True
                    except tg_errors.MessageNotModifiedError:
                        edited_ok = True
                    except Exception as exc:
                        if raise_transient and is_transient_error(exc):
                            raise
                        log.debug(
                            "Could not edit bot payment card photo %s/%s (%s); falling back to text edit",
                            tg_chat,
                            tg_msg_id,
                            exc,
                        )
                if not edited_ok:
                    try:
                        await edit_fn(
                            tg_chat,
                            tg_msg_id,
                            _render_plain_html(),
                            parse_mode="html",
                            link_preview=False,
                            buttons=None,
                        )
                        edited_ok = True
                    except tg_errors.MessageNotModifiedError:
                        edited_ok = True
                    except Exception as exc:
                        if raise_transient and is_transient_error(exc):
                            raise
                        log.debug("Could not edit bot payment card text %s/%s: %s", tg_chat, tg_msg_id, exc)

        if edited_ok:
            if card_id:
                self.store.update_pay_card(card_id, status=norm_status)
            claim_tok = str(card.get("claim_tok") or "").strip()
            if claim_tok:
                raw_claim = self.store.get(f"pay:{claim_tok}")
                if raw_claim:
                    with contextlib.suppress(ValueError):
                        crec = json.loads(raw_claim)
                        if isinstance(crec, dict) and not crec.get("claimed"):
                            crec["claimed"] = True
                            self.store.set(
                                f"pay:{claim_tok}",
                                json.dumps(crec, ensure_ascii=False, separators=(",", ":")),
                            )
        return edited_ok

    async def handle_pay_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle manual `[💸 确认收款]` / `[🧧 拆开红包]` inline button clicks from Telegram."""
        import tg_bridge.core as _core_mod

        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(_core_mod.PAY_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        from .webapp.auth import is_strict_owner

        if not is_strict_owner(self.store.owner, sender_id):
            return {"status": "forbidden", "toast": "⛔ 无权操作此收款/红包按钮"}

        tok = raw[len(_core_mod.PAY_CALLBACK_PREFIX) :].strip()
        raw_rec = self.store.get(f"pay:{tok}") if tok else None
        if not raw_rec:
            return {"status": "expired", "toast": "⚠️ 该操作记录不存在或已过期"}

        try:
            rec = json.loads(raw_rec)
        except ValueError:
            return {"status": "expired", "toast": "⚠️ 操作记录损坏"}

        if rec.get("claimed"):
            return {"status": "already_claimed", "toast": "✅ 该笔款项已处理"}

        if tok in self._pay_inflight:
            return {"status": "busy", "toast": "⏳ 正在微信界面点击中，请稍候…"}

        self._pay_inflight.add(tok)
        try:
            kind = str(rec["kind"])
            res = await self.wechat.claim_payment(
                str(rec["thread_id"]),
                kind,
                svr_id=str(rec.get("svr_id") or ""),
                hint_texts=list(rec.get("hint_texts") or []),
            )
            status = str(res.get("status") or "unknown")
            base_html = str(rec.get("base_html") or "")
            card_meta = rec.get("card_meta") if isinstance(rec.get("card_meta"), dict) else {}
            is_image_card = bool(card_meta.get("is_image_card"))
            hdr_html = str(card_meta.get("header_html") or "").strip()

            if status == "claimed":
                rec["claimed"] = True
                self.store.set(f"pay:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
                settled_st = "accepted" if kind == "transfer" else "opened"
                if pc := self.store.find_pay_card(
                    thread_id=str(rec.get("thread_id") or ""),
                    kind=kind,
                    svr_id=str(rec.get("svr_id") or ""),
                    msg_uid=str(rec.get("msg_uid") or ""),
                    allow_fallback=False,
                ):
                    self.store.update_pay_card(str(pc["card_id"]), status=settled_st)
                summary = escape_html(str(res.get("summary") or res.get("message") or "已成功领取"))
                edit_fn = getattr(self.bot, "edit_message", None)
                if callable(edit_fn):
                    status_line = f"✅ <b>已操作成功</b>：{summary}"
                    edit_text = (
                        (f"{hdr_html}\n{status_line}".strip() if hdr_html else status_line)
                        if is_image_card
                        else f"{base_html}\n{status_line}"
                    )
                    edit_kw: dict[str, Any] = {"buttons": None, "parse_mode": "html"}
                    if is_image_card:
                        settled_buf = await self._render_settled_pay_card(kind, card_meta)
                        if settled_buf is not None:
                            edit_kw["file"] = settled_buf
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, edit_text, **edit_kw)
                return {"status": "claimed", "toast": "✅ 领取/收款成功"}

            if status == "already_processed":
                rec["claimed"] = True
                self.store.set(f"pay:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
                settled_st = "accepted" if kind == "transfer" else "opened"
                if pc := self.store.find_pay_card(
                    thread_id=str(rec.get("thread_id") or ""),
                    kind=kind,
                    svr_id=str(rec.get("svr_id") or ""),
                    msg_uid=str(rec.get("msg_uid") or ""),
                    allow_fallback=False,
                ):
                    self.store.update_pay_card(str(pc["card_id"]), status=settled_st)
                note = escape_html(str(res.get("message") or "该笔款项已被处理"))
                edit_fn = getattr(self.bot, "edit_message", None)
                if callable(edit_fn):
                    status_line = f"ℹ️ <b>状态</b>：{note}"
                    edit_text = (
                        (f"{hdr_html}\n{status_line}".strip() if hdr_html else status_line)
                        if is_image_card
                        else f"{base_html}\n{status_line}"
                    )
                    edit_kw = {"buttons": None, "parse_mode": "html"}
                    if is_image_card:
                        settled_buf = await self._render_settled_pay_card(kind, card_meta)
                        if settled_buf is not None:
                            edit_kw["file"] = settled_buf
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, edit_text, **edit_kw)
                return {"status": "already_processed", "toast": "ℹ️ 该笔款项已被处理"}

            edited = False
            edit_fn = getattr(self.bot, "edit_message", None)
            if callable(edit_fn):
                mobile_line = "📱 <b>请在手机上查看</b>"
                edit_text = (
                    (f"{hdr_html}\n{mobile_line}".strip() if hdr_html else mobile_line)
                    if is_image_card
                    else f"{base_html}\n{mobile_line}"
                )
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, msg_id, edit_text, buttons=None, parse_mode="html")
                    edited = True
            if not edited:
                await self.bot.send_message(chat_id, "📱 请在手机上查看", reply_to=msg_id, parse_mode="html")
            return {"status": status, "toast": "📱 请在手机上查看", "alert": True}
        except TargetMismatchError as exc:
            await self.bot.send_message(
                chat_id,
                f"⛔ 操作已中止（防点错会话校验未通过）：<code>{escape_html(exc.message)}</code>",
                reply_to=msg_id,
                parse_mode="html",
            )
            return {"status": "target_mismatch", "toast": "⛔ 会话顶栏标题不匹配，已中止"}
        except WeChatdError as exc:
            await self.bot.send_message(
                chat_id,
                f"❌ 微信界面操作失败：<code>{escape_html(exc.message)}</code>",
                reply_to=msg_id,
                parse_mode="html",
            )
            return {"status": "error", "toast": f"❌ 操作失败：{exc.message[:40]}"}
        finally:
            self._pay_inflight.discard(tok)

    # --- remote WeChat message recall (/recall + TG MessageDeleted) -------
    @staticmethod
    def _recall_expired_msg(key_prefix: str) -> str:
        if key_prefix == "recall-del":
            return "已超过微信撤回时限（普通消息 2 分钟、文件 3 小时），微信端未撤回（仅从 Telegram 删除）"
        return "已超过微信撤回时限（普通消息 2 分钟、文件 3 小时），无法从微信撤回"

    @staticmethod
    def _recall_not_eligible_msg(key_prefix: str) -> str:
        if key_prefix == "recall-del":
            return "该类消息或会话不支持微信撤回，微信端未撤回（仅从 Telegram 删除）"
        return "该类消息或会话不支持微信撤回"

    def _claim_bounded_pair(
        self,
        cache: OrderedDict[tuple[int, int], None],
        chat_id: int,
        msg_id: int,
    ) -> bool:
        key = (int(chat_id), int(msg_id))
        if key in cache:
            return False
        cache[key] = None
        if len(cache) > self._handled_tg_msgs_cap:
            cache.popitem(last=False)
        return True

    @staticmethod
    def _prune_deadline_map(mapping: dict[str, float], *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        expired = [k for k, v in mapping.items() if v <= ts]
        for k in expired:
            mapping.pop(k, None)

    def _topic_for_chat(self, chat_id: int, thread_id: str) -> int | None:
        top = self.store.topic_for_thread(thread_id)
        if top is not None and int(top[0]) == int(chat_id) and int(top[1]) > 0:
            return int(top[1])
        return None

    async def _recall_tg_msg(
        self,
        chat_id: int,
        tg_msg: int,
        thread_id: str,
        wx_msg: str | None,
        wx_server: str | None,
        key_prefix: str,
    ) -> tuple[bool, str]:
        _ = (chat_id, tg_msg)
        if not wx_msg and not wx_server:
            return False, "这条消息还没有可用的微信消息 ID，暂时无法撤回"

        tag = (thread_id, str(wx_server)) if wx_server else None
        if tag is not None:
            if len(self._tg_recalls) > 500:
                self._tg_recalls.clear()
            self._tg_recalls.add(tag)
        self._prune_deadline_map(self._recent_tg_recall_threads)
        self._recent_tg_recall_threads[thread_id] = time.monotonic() + 15.0

        try:
            res = await self.wechat.revoke_message(
                thread_id,
                msg_uid=str(wx_msg or ""),
                svr_id=str(wx_server or ""),
            )
        except TargetMismatchError as exc:
            if tag is not None:
                self._tg_recalls.discard(tag)
            self._recent_tg_recall_threads.pop(thread_id, None)
            return False, f"撤回已中止（防点错会话校验未通过：{exc.message}）"
        except WeChatdError as exc:
            if tag is not None:
                self._tg_recalls.discard(tag)
            self._recent_tg_recall_threads.pop(thread_id, None)
            if exc.code == "recall_window_expired":
                return False, self._recall_expired_msg(key_prefix)
            if exc.code == "not_eligible":
                return False, self._recall_not_eligible_msg(key_prefix)
            if exc.code == "revoke_ui_failed":
                return False, exc.message
            return False, f"微信拒绝撤回（{exc.code}）"

        if res.get("revoked") or res.get("ok"):
            return True, "已从微信撤回"
        if tag is not None:
            self._tg_recalls.discard(tag)
        self._recent_tg_recall_threads.pop(thread_id, None)
        return False, "撤回状态未确认，请在手机微信确认"

    async def _delete_recalled_tg_msgs(
        self,
        chat_id: int,
        reply_id: int,
        cmd_msg_id: int | None,
        thread_id: str,
        wx_msg: str | None,
        wx_server: str | None,
    ) -> tuple[bool, int | None]:
        """Unmap and remove the recalled Telegram message(s) and triggering `/recall` command."""
        user_hit = self.store.tg_msgs_for_wx(thread_id, wx_msg, wx_server, side="user", tg_chat=chat_id)
        bot_hit = self.store.tg_msgs_for_wx(thread_id, wx_msg, wx_server, side="bot", tg_chat=chat_id)

        targets: list[int] = []
        for mid in (
            reply_id,
            *(user_hit[1] if user_hit else ()),
            *(bot_hit[1] if bot_hit else ()),
        ):
            if mid is not None and int(mid) not in targets:
                targets.append(int(mid))

        self.store.unmap_messages(chat_id, targets)

        to_delete = list(targets)
        if cmd_msg_id is not None and int(cmd_msg_id) not in to_delete:
            to_delete.append(int(cmd_msg_id))

        fallback_reply: int | None = targets[0] if targets else cmd_msg_id

        if self.user_ready and self.user is not None and hasattr(self.user, "delete_messages"):
            with contextlib.suppress(Exception):
                await self.user.delete_messages(chat_id, to_delete)
                return True, None

        if hasattr(self.bot, "delete_messages"):
            with contextlib.suppress(Exception):
                await self.bot.delete_messages(chat_id, to_delete)
                return True, None

        return False, fallback_reply

    def _schedule_delete_notice(self, chat_id: int, msg_id: int, delay: float) -> None:
        async def _drop() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                if hasattr(self.bot, "delete_messages"):
                    await self.bot.delete_messages(chat_id, [msg_id])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("Could not auto-delete recall notice %s in %s: %s", msg_id, chat_id, exc)

        task = asyncio.create_task(_drop(), name=f"del-notice-{chat_id}-{msg_id}")
        self._notice_tasks.add(task)
        task.add_done_callback(self._notice_tasks.discard)

    async def _send_recall_notice(
        self,
        chat_id: int,
        thread_id: str,
        info: str,
        *,
        tg_topic: int = 0,
        reply_to: int | None = None,
    ) -> None:
        topic = tg_topic if tg_topic > 0 else self._topic_for_chat(chat_id, thread_id)
        target = reply_to if reply_to is not None else topic
        kw: dict[str, Any] = {"silent": True}
        if target:
            kw["reply_to"] = target
        try:
            notice = await self.bot.send_message(chat_id, f"↩️ {info}", **kw)
        except Exception as exc:
            log.debug("Could not send recall notice in chat %s: %s", chat_id, exc)
            return
        notice_id = getattr(notice, "id", None)
        if notice_id is not None:
            self._schedule_delete_notice(chat_id, int(notice_id), float(self.config.recall_notice_ttl_sec))

    async def _report_recall_issue(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to: int | None = None,
        topic: int | None = None,
    ) -> None:
        target = reply_to if reply_to is not None else (topic if (topic and topic > 0) else None)
        kw: dict[str, Any] = {}
        if target is not None:
            kw["reply_to"] = target
        with contextlib.suppress(Exception):
            await self.bot.send_message(chat_id, f"⚠️ {text}", **kw)

    async def handle_recall_command(
        self,
        *,
        tg_chat: int,
        cmd_msg_id: int,
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        side: str = "user",
    ) -> dict[str, Any]:
        """Handle `/recall` (and `/revoke` alias) matching `wechat-telegram-bridge` UX."""
        if not self._claim_bounded_pair(self._handled_recall_cmds, tg_chat, cmd_msg_id):
            return {"status": "duplicate"}

        thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
        if not thread_id:
            noun = "话题" if tg_topic > 0 else "群"
            await self.bot.send_message(
                tg_chat,
                f"这个{noun}还没有绑定微信会话，发送 <code>/link</code> 绑定。",
                reply_to=cmd_msg_id,
                parse_mode="html",
            )
            return {"status": "unlinked"}

        effective_reply = (
            int(reply_to_msg_id)
            if (reply_to_msg_id is not None and int(reply_to_msg_id) > 0 and int(reply_to_msg_id) != int(tg_topic))
            else None
        )
        if not effective_reply:
            await self.bot.send_message(tg_chat, "请回复你要撤回的那条消息再发送 /recall", reply_to=cmd_msg_id)
            return {"status": "no_reply"}

        alt_side = "bot" if side == "user" else "user"
        entry = self.store.wx_entry_for_tg(tg_chat, effective_reply, side=side) or self.store.wx_entry_for_tg(
            tg_chat, effective_reply, side=alt_side
        )
        if not entry:
            await self._report_recall_issue(
                tg_chat,
                "找不到这条消息对应的微信记录",
                reply_to=cmd_msg_id,
                topic=tg_topic,
            )
            return {"status": "not_mapped"}

        _, wx_msg, wx_server = entry
        ok, info = await self._recall_tg_msg(tg_chat, effective_reply, thread_id, wx_msg, wx_server, "recall-cmd")
        if ok:
            deleted, fallback_reply = await self._delete_recalled_tg_msgs(
                tg_chat,
                effective_reply,
                cmd_msg_id,
                thread_id,
                wx_msg,
                wx_server,
            )
            await self._send_recall_notice(
                tg_chat,
                thread_id,
                info,
                tg_topic=tg_topic,
                reply_to=None if deleted else fallback_reply,
            )
            return {"status": "recalled"}

        await self._report_recall_issue(tg_chat, info, reply_to=cmd_msg_id, topic=tg_topic)
        return {"status": "failed", "message": info}

    async def handle_tg_delete(
        self,
        deleted_ids: Sequence[int],
        *,
        chat_id: int | None = None,
        side: str = "user",
    ) -> bool:
        """Auto-recall on single-message Telegram deletion (enabled by default, matching `wechat-telegram-bridge`)."""
        if not self.config.auto_revoke_on_delete:
            return False
        ids = [int(x) for x in deleted_ids if x is not None]
        if len(ids) != 1:
            return False

        tg_msg = ids[0]
        row = self.store.lookup_tg_delete(chat_id, tg_msg, side=side)
        if not row:
            return False
        resolved_chat, thread_id, wx_msg, wx_server = row
        if not self._claim_bounded_pair(self._handled_tg_deletes, resolved_chat, tg_msg):
            return False
        if not (wx_server and self.store.is_sent(thread_id, wx_server)):
            return False

        self.store.unmap_messages(resolved_chat, [tg_msg])
        topic = self._topic_for_chat(resolved_chat, thread_id)
        ok, info = await self._recall_tg_msg(resolved_chat, tg_msg, thread_id, wx_msg, wx_server, "recall-del")
        if ok:
            await self._send_recall_notice(resolved_chat, thread_id, info, tg_topic=topic or 0)
            return True

        await self._report_recall_issue(resolved_chat, info, topic=topic)
        return False

    # --- mobile session.read -> clear TG unread badge ---------------------
    async def _handle_session_read(self, data: dict[str, Any]) -> None:
        if not self.config.sync_read_to_tg or not self.user_ready or self.user is None:
            return
        thread_id = str(data.get("thread_id") or "").strip()
        if not thread_id or self.is_skipped_thread(thread_id):
            return

        is_oa = thread_id.startswith("gh_")
        topic_hit = self.store.topic_for_thread(thread_id)
        oa_forum_active = self.store.oa_forum_chat if self.config.oa_forum_enabled else None
        if topic_hit is not None and topic_hit[1] > 0 and (
            self.mode == "topics"
            or (is_oa and oa_forum_active == topic_hit[0])
            or self.store.chat_for_thread(thread_id) is None
        ):
            tg_chat, tg_topic = topic_hit
            if callable(self.user):
                with contextlib.suppress(Exception):
                    await self.user(
                        functions.messages.ReadDiscussionRequest(
                            peer=tg_chat,
                            msg_id=tg_topic,
                            read_max_id=2**31 - 1,
                        )
                    )
                with contextlib.suppress(Exception):
                    await self.user(
                        functions.messages.ReadMentionsRequest(
                            peer=tg_chat,
                            top_msg_id=tg_topic,
                        )
                    )
            return

        if self.mode == "topics" and topic_hit is not None and topic_hit[1] == 0:
            chat_id = topic_hit[0]
        else:
            chat_id = self.store.chat_for_thread(thread_id)
            if chat_id is None and topic_hit is not None and topic_hit[1] == 0:
                chat_id = topic_hit[0]
        if chat_id is None:
            return

        ack_fn = getattr(self.user, "send_read_acknowledge", None)
        if callable(ack_fn):
            with contextlib.suppress(Exception):
                await ack_fn(chat_id, max_id=0, clear_mentions=True)
                return
        if callable(self.user):
            with contextlib.suppress(Exception):
                await self.user(functions.messages.ReadHistoryRequest(peer=chat_id, max_id=0))

    # --- on-demand unlanded media fetch (`[📥 让微信下载并回传]`) ----------
    def _remember_unlanded_media(
        self,
        tg_chat: int,
        tg_msg_id: int,
        *,
        msg_type: str,
        filename: str,
        base_text: str,
        has_media: bool = True,
        delivered_size: int = 0,
    ) -> None:
        key = (int(tg_chat), int(tg_msg_id))
        self._unlanded_media_meta[key] = {
            "msg_type": msg_type,
            "filename": filename,
            "base_text": base_text,
            "has_media": bool(has_media),
            "delivered_size": max(0, int(delivered_size or 0)),
        }

    async def handle_media_fetch_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `[📥 让微信下载并回传]` button clicks on oversized/unlanded media notices."""
        import tg_bridge.core as _core_mod

        raw_cb = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw_cb.startswith(_core_mod.MEDIA_FETCH_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        from .webapp.auth import is_strict_owner

        if not is_strict_owner(self.store.owner, sender_id):
            return {"status": "forbidden", "toast": "⛔ 仅主人账号可操作此下载按钮", "alert": True}

        action = raw_cb[len(_core_mod.MEDIA_FETCH_CALLBACK_PREFIX) :].strip()
        msg_key = (int(chat_id), int(msg_id))
        if action == "busy" or msg_key in self._media_fetch_inflight:
            return {"status": "busy", "toast": "⏳ 正在等待微信下载原文件，请稍候…"}

        entry = self.store.wx_entry_for_tg(int(chat_id), int(msg_id), side="bot") or self.store.wx_entry_for_tg(
            int(chat_id), int(msg_id), side="user"
        )
        if not entry:
            return {"status": "not_found", "toast": "⚠️ 找不到该媒体对应的微信消息记录", "alert": True}

        thread_id, msg_uid_opt, svr_id_opt = entry
        msg_uid = str(msg_uid_opt or "")
        svr_id = str(svr_id_opt or "")
        if not thread_id or (not msg_uid and not svr_id):
            return {"status": "not_found", "toast": "⚠️ 找不到该媒体的微信消息标识", "alert": True}

        meta = self._unlanded_media_meta.get(msg_key) or {}
        base_text = str(meta.get("base_text") or "")
        orig_fname = str(meta.get("filename") or "")
        msg_type = str(meta.get("msg_type") or "file")
        has_media_flag: bool | None = bool(meta["has_media"]) if "has_media" in meta else None
        prev_delivered_size = max(0, int(meta.get("delivered_size") or 0))

        run_buttons = [[Button.inline("📥 让微信下载并回传", f"{_core_mod.MEDIA_FETCH_CALLBACK_PREFIX}run")]]
        busy_buttons = [[Button.inline("⏳ 微信下载中…", f"{_core_mod.MEDIA_FETCH_CALLBACK_PREFIX}busy")]]
        edit_fn = getattr(self.bot, "edit_message", None)
        delete_fn = getattr(self.bot, "delete_messages", None)

        self._media_fetch_inflight.add(msg_key)
        tmp_dir: str | None = None
        try:
            if callable(edit_fn):
                progress_line = (
                    f"{base_text}\n⏳ <i>正在微信中触发原文件下载，请稍候…</i>".strip()
                    if base_text
                    else "⏳ <i>正在微信中触发原文件下载，请稍候…</i>"
                )
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, msg_id, progress_line, buttons=busy_buttons, parse_mode="html")

            raw_bytes: bytes | None = None
            dl_mime = ""
            streamed_path: Path | None = None
            is_original = True
            declared_size = 0
            untriggered_reason = ""
            try:
                fetch_res = await self.wechat.fetch_media(
                    msg_uid or f"{thread_id}:0",
                    thread_id=thread_id,
                    svr_id=svr_id,
                    timeout=120.0,
                )
                effective_uid = str(fetch_res.get("msg_uid") or msg_uid)
                fname = str(fetch_res.get("filename") or orig_fname or f"{effective_uid.rsplit(':', 1)[-1]}.bin")
                fetched_size = int(fetch_res.get("size") or fetch_res.get("actual_size") or 0)
                declared_size = int(fetch_res.get("declared_size") or 0)
                is_original = bool(fetch_res.get("is_original", True))
                untriggered_reason = str(fetch_res.get("untriggered_reason") or "").strip()
                max_bot_upload = int(getattr(self.bot, "max_upload_bytes", 0) or 0)
                if max_bot_upload > 0 and fetched_size > max_bot_upload:
                    max_mb = int(getattr(self.bot, "max_upload_mb", max_bot_upload // (1024 * 1024)) or 50)
                    human_sz = format_human_bytes(fetched_size)
                    over_note = (
                        f"⚠️ <b>文件已在微信落盘（{escape_html(human_sz)}），但超过当前 Bot API 上传上限（{max_mb} MB），"
                        "请在微信端查看或配置自建 Local Bot API。</b>"
                    )
                    over_line = f"{base_text}\n{over_note}".strip() if base_text else over_note
                    if callable(edit_fn):
                        with contextlib.suppress(Exception):
                            await edit_fn(chat_id, msg_id, over_line, buttons=run_buttons, parse_mode="html")
                    return {
                        "status": "oversize",
                        "is_original": is_original,
                        "filename": fname,
                        "toast": f"⚠️ 文件 {human_sz} 超过 Bot API {max_mb}MB 上传上限",
                        "alert": True,
                    }
                if (
                    fetched_size > STREAM_MEDIA_THRESHOLD_BYTES
                    and callable(getattr(self.wechat, "download_media_to_file", None))
                ):
                    tmp_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix="wxbridge_fetch_")
                    dest = Path(tmp_dir) / (Path(fname).name or "media.bin")
                    streamed_path, dl_mime = await self.wechat.download_media_to_file(effective_uid, dest, tier="full")
                else:
                    raw_bytes, dl_mime = await self.wechat.download_media(effective_uid, tier="full")
            except WeChatdError as exc:
                if callable(edit_fn):
                    err_detail = escape_html(str(exc.message or exc.code or "下载失败").strip()[:120])
                    err_note = f"⚠️ <b>{err_detail}</b>"
                    err_line = f"{base_text}\n{err_note}".strip() if base_text else err_note
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, err_line, buttons=run_buttons, parse_mode="html")
                return {"status": "error", "error": exc.code, "toast": f"⚠️ {exc.message[:60]}", "alert": True}

            if msg_type == "image":
                if raw_bytes is not None:
                    raw_bytes, dl_mime, fname = await asyncio.to_thread(
                        normalize_image_bytes_and_filename,
                        raw_bytes,
                        dl_mime,
                        fname,
                        ffmpeg_bin=self.ffmpeg_bin,
                    )
                elif streamed_path is not None:
                    streamed_path, dl_mime, fname = await asyncio.to_thread(
                        normalize_image_file_in_place,
                        streamed_path,
                        dl_mime,
                        fname,
                        ffmpeg_bin=self.ffmpeg_bin,
                    )

            actual_size = streamed_path.stat().st_size if streamed_path is not None else len(raw_bytes or b"")
            max_bot_upload = int(getattr(self.bot, "max_upload_bytes", 0) or 0)
            if max_bot_upload > 0 and actual_size > max_bot_upload:
                max_mb = int(getattr(self.bot, "max_upload_mb", max_bot_upload // (1024 * 1024)) or 50)
                human_sz = format_human_bytes(actual_size)
                over_note = (
                    f"⚠️ <b>文件已在微信落盘（{escape_html(human_sz)}），但超过当前 Bot API 上传上限（{max_mb} MB），"
                    "请在微信端查看或配置自建 Local Bot API。</b>"
                )
                over_line = f"{base_text}\n{over_note}".strip() if base_text else over_note
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, over_line, buttons=run_buttons, parse_mode="html")
                return {
                    "status": "oversize",
                    "is_original": is_original,
                    "filename": fname,
                    "toast": f"⚠️ 文件 {human_sz} 超过 Bot API {max_mb}MB 上传上限",
                    "alert": True,
                }
            dims = (
                await asyncio.to_thread(probe_image_dimensions, streamed_path or raw_bytes)
                if msg_type == "image"
                else None
            )

            detail_parts: list[str] = []
            if dims is not None:
                detail_parts.append(f"{dims[0]}×{dims[1]}")
            if actual_size > 0:
                detail_parts.append(format_human_bytes(actual_size))
            if not is_original and declared_size > actual_size > 0:
                detail_parts.append(f"声明 {format_human_bytes(declared_size)}")
            detail_s = " · ".join(detail_parts)

            if not is_original:
                if untriggered_reason == "original_button_not_found":
                    reason_prefix = "未在微信预览窗定位到「查看原图」按钮，"
                elif untriggered_reason == "preview_not_opened":
                    reason_prefix = "未能打开微信图片预览窗触发「查看原图」，"
                else:
                    reason_prefix = ""
                base_partial = f"已回传当前可用版本（{detail_s}）" if detail_s else "已回传当前可用版本"
                partial_tag = f"{reason_prefix}{base_partial}"
                partial_line = (
                    f"{base_text}\n⚠️ <b>{escape_html(partial_tag)}</b>".strip()
                    if base_text
                    else f"⚠️ <b>{escape_html(partial_tag)}</b>"
                )
                # When the message already displays this same (or larger) non-original media,
                # update the status caption in-place without re-uploading or sending a duplicate message.
                if (
                    has_media_flag is True
                    and prev_delivered_size > 0
                    and actual_size <= prev_delivered_size
                    and callable(edit_fn)
                ):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, partial_line, buttons=run_buttons, parse_mode="html")
                    return {
                        "status": "delivered",
                        "is_original": False,
                        "filename": fname,
                        "toast": f"⚠️ {partial_tag}"[:64],
                    }

            if streamed_path is not None:
                file_arg: Any = await upload_file_fast(
                    self.bot,
                    streamed_path,
                    file_name=fname,
                    workers=self.config.transfer_parallel_connections,
                    part_size=self.config.transfer_part_size_bytes,
                )
            else:
                assert raw_bytes is not None
                if len(raw_bytes) > 10 * 1024 * 1024:
                    file_arg = await upload_file_fast(
                        self.bot,
                        raw_bytes,
                        file_name=fname,
                        workers=self.config.transfer_parallel_connections,
                        part_size=self.config.transfer_part_size_bytes,
                    )
                else:
                    file_arg = io.BytesIO(raw_bytes)
                    file_arg.name = fname

            if msg_type == "file":
                force_doc = True
            elif msg_type == "image":
                force_doc = await asyncio.to_thread(
                    should_send_image_as_document,
                    streamed_path or raw_bytes,
                    byte_size=actual_size,
                )
            else:
                force_doc = False

            media_extra_kw: dict[str, Any] = {"supports_streaming": True} if msg_type == "video" else {}
            topic_hit = self.store.topic_for_thread(thread_id)
            topic_reply_to = (
                int(topic_hit[1])
                if (topic_hit is not None and int(topic_hit[0]) == int(chat_id) and int(topic_hit[1]) > 0)
                else None
            )

            def _rewind_file_arg() -> None:
                if hasattr(file_arg, "seek"):
                    with contextlib.suppress(Exception):
                        file_arg.seek(0)

            async def _try_edit_media_in_place(text_val: str, *, buttons_val: Any) -> bool:
                if not callable(edit_fn):
                    return False
                _rewind_file_arg()
                try:
                    await edit_fn(
                        int(chat_id),
                        int(msg_id),
                        text_val,
                        file=file_arg,
                        force_document=force_doc,
                        buttons=buttons_val,
                        parse_mode="html",
                        **media_extra_kw,
                    )
                    return True
                except Exception as exc:
                    if exc.__class__.__name__ == "MessageNotModifiedError":
                        return True
                    if not force_doc and is_photo_rejected_error(exc):
                        _rewind_file_arg()
                        try:
                            await edit_fn(
                                int(chat_id),
                                int(msg_id),
                                text_val,
                                file=file_arg,
                                force_document=True,
                                buttons=buttons_val,
                                parse_mode="html",
                                **media_extra_kw,
                            )
                            return True
                        except Exception as retry_exc:
                            if retry_exc.__class__.__name__ == "MessageNotModifiedError":
                                return True
                            log.debug("In-place media edit retry as document failed for %s: %s", msg_key, retry_exc)
                            return False
                    log.debug("In-place media edit unavailable for %s; falling back to send+delete: %s", msg_key, exc)
                    return False

            async def _send_replacement_file(caption_val: str | None, *, buttons_val: Any) -> Any:
                _rewind_file_arg()
                send_kw: dict[str, Any] = {
                    "parse_mode": "html",
                    "force_document": force_doc,
                    **media_extra_kw,
                }
                if topic_reply_to is not None:
                    send_kw["reply_to"] = topic_reply_to
                if buttons_val is not None:
                    send_kw["buttons"] = buttons_val
                try:
                    return await self.bot.send_file(
                        int(chat_id),
                        file_arg,
                        caption=caption_val,
                        **send_kw,
                    )
                except Exception as exc:
                    if force_doc or not is_photo_rejected_error(exc):
                        raise
                    _rewind_file_arg()
                    return await self.bot.send_file(
                        int(chat_id),
                        file_arg,
                        caption=caption_val,
                        **{**send_kw, "force_document": True},
                    )

            async def _delete_placeholder() -> bool:
                if not callable(delete_fn):
                    return False
                try:
                    await delete_fn(int(chat_id), [int(msg_id)])
                    return True
                except Exception as exc:
                    log.debug("Failed deleting old placeholder message %s: %s", msg_key, exc)
                    return False

            if is_original:
                if msg_type == "image":
                    orig_caption = ""
                elif msg_type == "video":
                    orig_caption = base_text
                else:
                    cap_suffix = f"（{detail_s}）" if detail_s else ""
                    orig_caption = f"📥 <code>{escape_html(fname)}</code>{cap_suffix}"

                if has_media_flag is not False and await _try_edit_media_in_place(orig_caption, buttons_val=None):
                    self._unlanded_media_meta.pop(msg_key, None)
                    return {
                        "status": "delivered",
                        "is_original": True,
                        "filename": fname,
                        "toast": "✅ 原图已更新" if msg_type == "image" else "✅ 原文件已更新",
                    }

                sent = await _send_replacement_file(orig_caption or None, buttons_val=None)
                self._record_tg_msg(
                    sent,
                    tg_chat=int(chat_id),
                    thread_id=thread_id,
                    msg_uid=effective_uid,
                    svr_id=svr_id,
                    snippet_text=fname,
                )
                deleted = await _delete_placeholder()
                if not deleted and callable(edit_fn):
                    done_line = (
                        f"{base_text}\n✅ <b>原文件已下载并回传</b>".strip()
                        if base_text
                        else "✅ <b>原文件已下载并回传</b>"
                    )
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, done_line, buttons=None, parse_mode="html")
                self._unlanded_media_meta.pop(msg_key, None)
                return {"status": "delivered", "is_original": True, "filename": fname, "toast": "✅ 原文件已回传"}

            if has_media_flag is not False and await _try_edit_media_in_place(partial_line, buttons_val=run_buttons):
                self._remember_unlanded_media(
                    int(chat_id),
                    int(msg_id),
                    msg_type=msg_type,
                    filename=fname,
                    base_text=base_text,
                    has_media=True,
                    delivered_size=actual_size,
                )
                return {
                    "status": "delivered",
                    "is_original": False,
                    "filename": fname,
                    "toast": f"⚠️ {partial_tag}"[:64],
                }

            sent = await _send_replacement_file(partial_line, buttons_val=run_buttons)
            self._record_tg_msg(
                sent,
                tg_chat=int(chat_id),
                thread_id=thread_id,
                msg_uid=effective_uid,
                svr_id=svr_id,
                snippet_text=fname,
            )
            deleted = await _delete_placeholder()
            sent_id = getattr(sent, "id", None)
            if sent_id is not None:
                self._remember_unlanded_media(
                    int(chat_id),
                    int(sent_id),
                    msg_type=msg_type,
                    filename=fname,
                    base_text=base_text,
                    has_media=True,
                    delivered_size=actual_size,
                )
            if deleted:
                self._unlanded_media_meta.pop(msg_key, None)
            elif callable(edit_fn):
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, msg_id, partial_line, buttons=None if sent_id is not None else run_buttons, parse_mode="html")
            return {
                "status": "delivered",
                "is_original": False,
                "filename": fname,
                "toast": f"⚠️ {partial_tag}"[:64],
            }
        finally:
            self._media_fetch_inflight.discard(msg_key)
            if tmp_dir is not None:
                await asyncio.to_thread(shutil.rmtree, tmp_dir, True)

    # --- incoming friend verification requests (`friend_request.created`) -
    @staticmethod
    def _format_friend_request_html(rec: dict[str, Any], *, status_line: str = "") -> str:
        nick = escape_html(str(rec.get("nickname") or rec.get("wxid") or "新朋友"))
        alias = str(rec.get("alias") or "").strip()
        wxid = str(rec.get("wxid") or "").strip()
        scene_lbl = escape_html(str(rec.get("scene_label") or "好友申请"))
        region = escape_html(str(rec.get("region") or "").strip())
        sign = escape_html(str(rec.get("signature") or "").strip())
        greeting = escape_html(str(rec.get("greeting") or "").strip())

        lines = [f"👋 <b>新的微信好友申请</b> · <b>{nick}</b>"]
        id_parts = []
        if alias:
            id_parts.append(f"微信号：<code>{escape_html(alias)}</code>")
        elif wxid and not wxid.startswith("v3_"):
            id_parts.append(f"ID：<code>{escape_html(wxid)}</code>")
        id_parts.append(f"来源：{scene_lbl}")
        if region:
            id_parts.append(f"地区：{region}")
        lines.append(" · ".join(id_parts))
        if sign:
            lines.append(f"签名：{sign}")
        if greeting:
            lines.append(f"<blockquote>💬 {greeting}</blockquote>")
        if status_line:
            lines.append(status_line)
        return "\n".join(lines)

    def _build_friend_req_buttons(self, tok: str) -> list[list[Any]]:
        import tg_bridge.core as _core_mod

        return [
            [
                Button.inline("✅ 通过验证", f"{_core_mod.FRIEND_REQ_CALLBACK_PREFIX}ok:{tok}"),
                Button.inline("✏️ 通过并设备注", f"{_core_mod.FRIEND_REQ_CALLBACK_PREFIX}rmk:{tok}"),
            ]
        ]

    async def _handle_friend_request_created(self, data: dict[str, Any]) -> None:
        owner = self.store.owner
        if owner is None:
            return
        req_id = str(data.get("request_id") or "").strip()
        tok = req_id[3:13] if req_id.startswith("fr_") and len(req_id) >= 11 else secrets.token_hex(5)
        rec = {
            "tok": tok,
            "request_id": req_id,
            "wxid": str(data.get("wxid") or ""),
            "alias": str(data.get("alias") or ""),
            "nickname": str(data.get("nickname") or ""),
            "greeting": str(data.get("greeting") or ""),
            "scene_label": str(data.get("scene_label") or "好友申请"),
            "region": str(data.get("region") or ""),
            "signature": str(data.get("signature") or ""),
            "avatar_url": str(data.get("avatar_url") or ""),
            "accepted": False,
            "created_at": time.time(),
        }
        self.store.set(f"freq:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
        if req_id:
            self.store.set(f"freq_id:{req_id}", tok)

        html_text = self._format_friend_request_html(rec)
        buttons = self._build_friend_req_buttons(tok)
        avatar_url = rec["avatar_url"]
        sent = None
        if avatar_url.startswith(("http://", "https://")):
            cover_hit = await fetch_link_cover_photo(avatar_url, http_client=self._get_http_client())
            if cover_hit is not None:
                av_bytes, av_name = cover_hit
                buf = io.BytesIO(av_bytes)
                buf.name = av_name
                sent = await self.bot.send_file(int(owner), buf, caption=html_text, buttons=buttons, parse_mode="html")
        if sent is None:
            sent = await self.bot.send_message(int(owner), html_text, buttons=buttons, parse_mode="html")
        sent_id = getattr(sent, "id", None)
        if sent_id is not None:
            rec["tg_msg_id"] = int(sent_id)
            self.store.set(f"freq:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))

    async def _execute_friend_accept(
        self,
        tok: str,
        rec: dict[str, Any],
        *,
        remark: str = "",
        chat_id: int,
        card_msg_id: int = 0,
    ) -> dict[str, Any]:
        if tok in self._friend_req_inflight:
            return {"status": "busy", "toast": "⏳ 正在微信中通过验证，请稍候…"}

        self._friend_req_inflight.add(tok)
        try:
            res = await self.wechat.accept_friend(
                request_id=str(rec.get("request_id") or ""),
                wxid=str(rec.get("wxid") or ""),
                nickname=str(rec.get("nickname") or ""),
                greeting=str(rec.get("greeting") or ""),
                remark=remark.strip(),
            )
            resolved_wxid = str(res.get("wxid") or rec.get("wxid") or "")
            final_remark = remark.strip() or str(res.get("remark") or "")
            rec["accepted"] = True
            if resolved_wxid:
                rec["wxid"] = resolved_wxid
            if final_remark:
                rec["remark"] = final_remark
            self.store.set(f"freq:{tok}", json.dumps(rec, ensure_ascii=False, separators=(",", ":")))

            rmk_note = f"（备注：<b>{escape_html(final_remark)}</b>）" if final_remark else ""
            status_html = f"✅ <b>已通过好友验证</b>{rmk_note}"
            updated_html = self._format_friend_request_html(rec, status_line=status_html)

            open_btns: list[list[Any]] | None = None
            if resolved_wxid and not resolved_wxid.startswith("v3_"):
                cb_open = self.commands._register_ui_token({"action": "open", "wxid": resolved_wxid})
                open_btns = [[Button.inline("💬 创建并打开会话", cb_open)]]

            target_mid = card_msg_id or int(rec.get("tg_msg_id") or 0)
            edit_fn = getattr(self.bot, "edit_message", None)
            if callable(edit_fn) and target_mid > 0:
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, target_mid, updated_html, buttons=open_btns, parse_mode="html")
            return {"status": "accepted", "wxid": resolved_wxid, "remark": final_remark, "toast": "✅ 已通过好友验证"}
        except WeChatdError as exc:
            return {
                "status": "error",
                "error": exc.code,
                "message": exc.message,
                "toast": f"⚠️ {exc.message[:60]}",
                "alert": True,
            }
        finally:
            self._friend_req_inflight.discard(tok)

    async def handle_friend_request_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `[✅ 通过验证]` and `[✏️ 通过并设备注]` button clicks (`wxfr:`)."""
        import tg_bridge.core as _core_mod

        raw_cb = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw_cb.startswith(_core_mod.FRIEND_REQ_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        from .webapp.auth import is_strict_owner

        if not is_strict_owner(self.store.owner, sender_id):
            return {"status": "forbidden", "toast": "⛔ 无权操作好友验证面板", "alert": True}

        body = raw_cb[len(_core_mod.FRIEND_REQ_CALLBACK_PREFIX) :].strip()
        action, sep, tok = body.partition(":")
        if not sep or not tok:
            return {"status": "invalid", "toast": "⚠️ 无效的操作令牌"}

        raw_rec = self.store.get(f"freq:{tok}")
        if not raw_rec:
            return {"status": "expired", "toast": "⚠️ 该好友申请记录不存在或已过期", "alert": True}
        try:
            rec = json.loads(raw_rec)
        except ValueError:
            return {"status": "expired", "toast": "⚠️ 申请记录损坏", "alert": True}

        if rec.get("accepted"):
            return {"status": "already_accepted", "toast": "✅ 该好友申请已通过"}

        if action == "ok":
            assert sender_id is not None
            self._pending_friend_remark.pop(int(sender_id), None)
            return await self._execute_friend_accept(tok, rec, remark="", chat_id=chat_id, card_msg_id=msg_id)

        if action == "rmk":
            assert sender_id is not None
            uid = int(sender_id)
            self._pending_friend_remark[uid] = (tok, int(chat_id), int(msg_id))
            nick = escape_html(str(rec.get("nickname") or rec.get("wxid") or "新朋友"))
            await self.bot.send_message(
                chat_id,
                f"✏️ 请直接发送要为 <b>{nick}</b> 设置的微信备注名（发送 <code>/cancel</code> 取消）：",
                reply_to=msg_id,
                parse_mode="html",
            )
            return {"status": "awaiting_remark", "toast": "✏️ 请输入备注名"}

        return {"status": "unknown", "toast": ""}

    async def handle_private_friend_remark_input(
        self,
        *,
        sender_id: int | None,
        chat_id: int,
        text: str,
    ) -> bool:
        """Consume plain-text private reply when owner is prompted for a friend-accept remark."""
        if sender_id is None:
            return False
        pending = self._pending_friend_remark.get(int(sender_id))
        if pending is None:
            return False
        clean = (text or "").strip()
        if not clean:
            return False
        if clean.lower() in ("/cancel", "取消"):
            self._pending_friend_remark.pop(int(sender_id), None)
            await self.bot.send_message(chat_id, "已取消备注输入，你仍可随时点击原卡片按钮通过验证。")
            return True
        if clean.startswith("/"):
            return False

        self._pending_friend_remark.pop(int(sender_id), None)
        tok, card_chat, card_mid = pending
        raw_rec = self.store.get(f"freq:{tok}")
        if not raw_rec:
            await self.bot.send_message(chat_id, "⚠️ 该好友申请记录已过期。")
            return True
        rec = json.loads(raw_rec)
        res = await self._execute_friend_accept(tok, rec, remark=clean, chat_id=card_chat, card_msg_id=card_mid)
        if res.get("status") == "accepted":
            await self.bot.send_message(
                chat_id,
                f"✅ 已通过 <b>{escape_html(str(rec.get('nickname') or ''))}</b> 的好友验证，备注设为：<code>{escape_html(clean)}</code>",
                parse_mode="html",
            )
        else:
            await self.bot.send_message(
                chat_id,
                f"❌ 通过好友申请失败：<code>{escape_html(str(res.get('message') or res.get('toast') or '未知错误'))}</code>",
                parse_mode="html",
            )
        return True

    # --- active WeChat Pat (`/pat` & `👋` Emoji Reaction) ------------------
    async def handle_pat_command(
        self,
        *,
        tg_chat: int,
        cmd_msg_id: int,
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        side: str = "user",
    ) -> dict[str, Any]:
        """Trigger WeChat native '拍一拍' on the replied message sender (or 1v1 peer)."""
        if cmd_msg_id > 0 and not self._claim_bounded_pair(self._handled_pat_cmds, tg_chat, cmd_msg_id):
            return {"status": "duplicate"}

        thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
        if not thread_id:
            noun = "话题" if tg_topic > 0 else "群"
            await self.bot.send_message(
                tg_chat,
                f"这个{noun}还没有绑定微信会话，发送 <code>/link</code> 绑定。",
                reply_to=cmd_msg_id if cmd_msg_id > 0 else None,
                parse_mode="html",
            )
            return {"status": "unlinked"}

        effective_reply = (
            int(reply_to_msg_id)
            if (reply_to_msg_id is not None and int(reply_to_msg_id) > 0 and int(reply_to_msg_id) != int(tg_topic))
            else None
        )
        wx_msg = ""
        wx_svr = ""
        if effective_reply:
            alt_side = "bot" if side == "user" else "user"
            entry = self.store.wx_entry_for_tg(tg_chat, effective_reply, side=side) or self.store.wx_entry_for_tg(
                tg_chat, effective_reply, side=alt_side
            )
            if not entry:
                await self._report_recall_issue(
                    tg_chat,
                    "找不到这条消息对应的微信记录，无法拍一拍",
                    reply_to=cmd_msg_id if cmd_msg_id > 0 else None,
                    topic=tg_topic,
                )
                return {"status": "not_mapped"}
            wx_msg = str(entry[1] or "")
            wx_svr = str(entry[2] or "")
        elif thread_id.endswith("@chatroom"):
            await self._report_recall_issue(
                tg_chat,
                "微信群聊内请先回复要拍一拍的那条群友消息，再发送 /pat",
                reply_to=cmd_msg_id if cmd_msg_id > 0 else None,
                topic=tg_topic,
            )
            return {"status": "reply_required"}

        self._prune_deadline_map(self._recent_tg_pats)
        self._recent_tg_pats[thread_id] = time.monotonic() + 10.0
        try:
            res = await self.wechat.pat_message(thread_id, msg_uid=wx_msg, svr_id=wx_svr)
        except WeChatdError as exc:
            self._recent_tg_pats.pop(thread_id, None)
            await self._report_recall_issue(
                tg_chat,
                exc.message,
                reply_to=cmd_msg_id if cmd_msg_id > 0 else None,
                topic=tg_topic,
            )
            return {"status": "failed", "error": exc.code, "message": exc.message}

        pat_svr = str(res.get("svr_id") or "")
        if pat_svr:
            self.store.add_sent(thread_id, pat_svr)

        if cmd_msg_id > 0:
            if self.user_ready and self.user is not None and hasattr(self.user, "delete_messages"):
                with contextlib.suppress(Exception):
                    await self.user.delete_messages(tg_chat, [cmd_msg_id])
            elif hasattr(self.bot, "delete_messages"):
                with contextlib.suppress(Exception):
                    await self.bot.delete_messages(tg_chat, [cmd_msg_id])

        pat_txt = str(res.get("text") or "").strip() or f"拍了拍 {self.contact_display_name(thread_id)}"
        kw: dict[str, Any] = {"silent": True, "parse_mode": "html"}
        if effective_reply:
            kw["reply_to"] = effective_reply
        elif tg_topic > 0:
            kw["reply_to"] = tg_topic
        await self.bot.send_message(tg_chat, format_pat(pat_txt), **kw)
        return {"status": "patted", "text": pat_txt}

    async def handle_tg_reaction(
        self,
        *,
        tg_chat: int,
        tg_msg_id: int,
        emoji: str,
        sender_id: int | None,
    ) -> dict[str, Any]:
        """Trigger WeChat native '拍一拍' when owner adds a `👋` Emoji Reaction to a bridged message."""
        if not self.config.pat_on_reaction or emoji != "👋":
            return {"status": "ignored"}
        from .webapp.auth import is_strict_owner

        if not is_strict_owner(self.store.owner, sender_id):
            return {"status": "forbidden"}
        if not self._claim_bounded_pair(self._handled_reaction_pats, tg_chat, tg_msg_id):
            return {"status": "duplicate"}

        entry = self.store.wx_entry_for_tg(tg_chat, tg_msg_id, side="bot") or self.store.wx_entry_for_tg(
            tg_chat, tg_msg_id, side="user"
        )
        if not entry:
            return {"status": "not_mapped"}
        thread_id, wx_msg_opt, wx_svr_opt = entry
        self._prune_deadline_map(self._recent_tg_pats)
        self._recent_tg_pats[thread_id] = time.monotonic() + 10.0
        try:
            res = await self.wechat.pat_message(
                thread_id,
                msg_uid=str(wx_msg_opt or ""),
                svr_id=str(wx_svr_opt or ""),
            )
            pat_svr = str(res.get("svr_id") or "")
            if pat_svr:
                self.store.add_sent(thread_id, pat_svr)
            return {"status": "patted", "text": str(res.get("text") or "")}
        except WeChatdError as exc:
            self._recent_tg_pats.pop(thread_id, None)
            return {"status": "failed", "error": exc.code, "message": exc.message}

    # --- Telegram MessageEdited -> atomic WeChat recall + resend ----------
    async def handle_tg_edit(
        self,
        *,
        tg_chat: int,
        tg_msg_id: int,
        new_text: str,
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        reply_sender_name: str = "",
        reply_text: str = "",
        side: str = "user",
        has_media: bool = False,
        is_forwarded: bool = False,
    ) -> dict[str, Any]:
        """Atomically recall an eligible self-sent WeChat text message and resend `new_text` on Telegram edit."""
        if not self.config.auto_replace_on_edit or is_forwarded or has_media:
            return {"status": "ignored"}
        raw = (new_text or "").strip()
        if not raw or raw.startswith("/") or raw.lstrip().startswith("//"):
            return {"status": "ignored"}

        thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
        if not thread_id:
            return {"status": "unlinked"}

        alt_side = "bot" if side == "user" else "user"
        entry = self.store.wx_entry_for_tg(tg_chat, tg_msg_id, side=side) or self.store.wx_entry_for_tg(
            tg_chat, tg_msg_id, side=alt_side
        )
        if not entry:
            return {"status": "not_mapped"}
        mapped_thread, wx_msg_opt, wx_svr_opt = entry
        if mapped_thread != thread_id:
            thread_id = mapped_thread
        wx_msg = str(wx_msg_opt or "")
        wx_svr = str(wx_svr_opt or "")
        if not self.store.is_sent(thread_id, wx_svr, wx_msg):
            return {"status": "not_sender"}

        norm_new = self._normalize_outgoing_text(new_text)
        prev_snip = self._msg_snippets.get((int(tg_chat), int(tg_msg_id)))
        if prev_snip is not None and self._normalize_outgoing_text(prev_snip[1]) == norm_new:
            return {"status": "unchanged"}

        edit_key = (int(tg_chat), int(tg_msg_id), norm_new)
        if edit_key in self._handled_tg_edits:
            return {"status": "duplicate"}
        self._handled_tg_edits[edit_key] = None
        while len(self._handled_tg_edits) > 1000:
            self._handled_tg_edits.popitem(last=False)

        saved_ctx = self._outgoing_reply_ctx.get((int(tg_chat), int(tg_msg_id)))
        eff_reply_id = reply_to_msg_id if reply_to_msg_id is not None else (saved_ctx[0] if saved_ctx else None)
        eff_reply_sender = reply_sender_name or (saved_ctx[1] if saved_ctx else "")
        eff_reply_text = reply_text or (saved_ctx[2] if saved_ctx else "")

        quote_prefix = self._build_reply_quote_prefix(
            tg_chat,
            eff_reply_id,
            thread_id=thread_id,
            side=side,
            reply_sender_name=eff_reply_sender,
            reply_text=eff_reply_text,
        )
        r_uid, r_svr = self._resolve_reply_wx_target(tg_chat, thread_id, eff_reply_id, side=side)
        mentions = await self._extract_group_mentions(thread_id, norm_new)

        tag = (thread_id, wx_svr)
        if len(self._tg_recalls) > 500:
            self._tg_recalls.clear()
        self._tg_recalls.add(tag)
        self._prune_deadline_map(self._recent_tg_recall_threads)
        self._recent_tg_recall_threads[thread_id] = time.monotonic() + 15.0
        inflight_ev = self._begin_inflight_send(thread_id)
        try:
            res = await self.wechat.replace_text(
                thread_id,
                norm_new,
                msg_uid=wx_msg,
                svr_id=wx_svr,
                quote_prefix=quote_prefix,
                reply_msg_uid=r_uid,
                reply_svr_id=r_svr,
                mentions=mentions,
            )
            new_svr = str(res.get("svr_id") or "")
            new_uid = str(res.get("msg_uid") or "")
            self._record_outgoing_wx_mapping(
                tg_chat=tg_chat,
                tg_msg_id=tg_msg_id,
                side=side,
                thread_id=thread_id,
                msg_uid=new_uid,
                svr_id=new_svr,
                text=new_text,
            )
            await self._send_recall_notice(
                tg_chat,
                thread_id,
                "已撤回原消息并重发修改内容",
                tg_topic=tg_topic,
                reply_to=tg_msg_id,
            )
            return {"status": "replaced", "svr_id": new_svr, "msg_uid": new_uid}
        except WeChatdError as exc:
            self._tg_recalls.discard(tag)
            self._recent_tg_recall_threads.pop(thread_id, None)
            if exc.code == "replace_not_text":
                return {"status": "ignored", "error": exc.code}
            if exc.code == "recall_window_expired":
                warn = "已超过微信 2 分钟撤回时限，编辑内容未同步到微信"
            else:
                warn = f"编辑撤回重发失败：{exc.message}"
            await self._report_recall_issue(tg_chat, warn, reply_to=tg_msg_id, topic=tg_topic)
            return {"status": "failed", "error": exc.code, "message": warn}
        finally:
            self._end_inflight_send(thread_id, inflight_ev)

    async def handle_telethon_edit_event(self, event: Any, *, via_bot: bool = False) -> dict[str, Any]:
        """Adapter converting Telethon `events.MessageEdited.Event` into `handle_tg_edit`."""
        msg = event.message
        tg_chat = int(event.chat_id)
        tg_msg_id = int(msg.id)
        if self._consume_self_edited_user_msg(tg_chat, tg_msg_id):
            return {"status": "ignored"}
        await self._ensure_bot_identity()
        sender_id = getattr(msg, "sender_id", None) or getattr(event, "sender_id", None)
        if self._bot_id is not None and sender_id == self._bot_id:
            return {"status": "ignored"}
        if via_bot:
            owner = self.store.owner
            if owner is None or sender_id is None or int(sender_id) != int(owner):
                return {"status": "ignored"}

        is_forwarded = extract_tg_fwd_info(msg) is not None
        has_media = any(
            getattr(msg, attr, None) is not None
            for attr in ("photo", "video", "document", "voice", "sticker", "geo")
        )
        tg_topic, reply_to_msg_id = extract_topic_and_reply(msg)
        if via_bot and self.user_ready and -1000000000000 < tg_chat < 0 and tg_topic == 0:
            return {"status": "ignored"}

        return await self.handle_tg_edit(
            tg_chat=tg_chat,
            tg_msg_id=tg_msg_id,
            new_text=str(getattr(msg, "raw_text", "") or ""),
            tg_topic=tg_topic,
            reply_to_msg_id=reply_to_msg_id,
            side="bot" if via_bot else "user",
            has_media=has_media,
            is_forwarded=is_forwarded,
        )
