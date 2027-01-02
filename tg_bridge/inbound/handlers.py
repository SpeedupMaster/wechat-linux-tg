"""Table-driven inbound WeChat -> Telegram message handlers with UTF-16 chunking, safe captions & streaming."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from telethon import Button, errors
from telethon.tl import types

from .. import article as _articles_mod
from .. import stickers as _stickers_mod
from .. import xhs as _xhs_mod
from ..cards import (
    extract_text_link,
    identify_link_source,
    render_chat_history_card,
    render_contact_card,
    render_link_card,
    render_mini_program_card,
    render_oa_multi_card,
    render_red_packet_card,
    render_transfer_card,
)
from ..client import WeChatdError
from ..emojis import convert_wechat_emojis
from ..formatting import (
    build_location_venue,
    chat_history_filename,
    enrich_link_metadata,
    escape_html,
    fetch_link_cover_photo,
    format_call_record,
    format_channels_card,
    format_chat_history_summary,
    format_contact_card,
    format_favorite_note,
    format_group_announcement,
    format_group_note,
    format_link_card,
    format_location,
    format_location_sharing,
    format_oa_secondary_articles,
    format_oa_single_push_caption,
    format_pat,
    format_quote_blockquote,
    format_red_packet,
    format_revoke_notice,
    format_sender_header,
    format_split_bill,
    format_system,
    format_template_notification,
    format_text_message,
    format_transfer,
    format_xhs_caption,
    localize_chat_history_text,
    localize_chat_history_title,
    render_chat_history_html,
)
from ..forwards import extract_tg_media_uid, extract_tg_msg_date
from ..media import (
    MediaConversionError,
    animated_to_webm_sticker,
    decrypt_wechat_emoticon_aes,
    format_human_bytes,
    normalize_image_bytes_and_filename,
    normalize_image_file_in_place,
    normalize_static_sticker_webp,
    probe_image_dimensions,
    probe_sticker_image,
    probe_webm_video_meta,
    should_send_image_as_document,
    sniff_sticker_format,
)
from ..social import (
    clean_tracking_url,
    is_bili_video_url,
    is_douyin_video_url,
    is_xhs_note_url,
)
from ..tgtransfer import upload_file_fast
from ..utils.tg_helpers import (
    is_safe_public_url,
    is_topic_deleted_error,
    is_transient_error,
    send_html_chunked,
    send_media_with_safe_caption,
)

if TYPE_CHECKING:
    from ..core import BridgeCore

log = logging.getLogger(__name__)

_GENERIC_LINK_TITLES = frozenset({"小红书笔记", "抖音视频", "哔哩哔哩视频", "快手作品", "分享链接"})
STREAM_MEDIA_THRESHOLD_BYTES = 8 * 1024 * 1024  # 8 MiB
SNIPPET_MAX_CHARS = 200
OA_CARD_MAX_ARTICLES = 8


def _first_http_url(*candidates: Any) -> str:
    """Return the first candidate string that is an HTTP(S) URL, ignoring non-URL CDN IDs."""
    for cand in candidates:
        val = str(cand or "").strip()
        if val.startswith(("http://", "https://")):
            return val
    return ""


def _truncate_oa_button_title(title: str, *, max_units: int = 40) -> str:
    """Truncate a secondary Official Account article title to fit cleanly on a full-width Telegram inline button."""
    clean = " ".join((title or "").split())
    if not clean:
        return "阅读文章"
    units = sum(1 if ord(ch) < 128 else 2 for ch in clean)
    if units <= max_units:
        return clean
    budget = max(4, max_units - 2)
    acc: list[str] = []
    used = 0
    for ch in clean:
        w = 1 if ord(ch) < 128 else 2
        if used + w > budget:
            break
        acc.append(ch)
        used += w
    return "".join(acc).rstrip() + "…"


@dataclass
class InboundMessageContext:
    data: dict[str, Any]
    thread_id: str
    tg_chat: int
    tg_topic: int
    reply_to: int | None
    quote_mapped: bool
    msg_uid: str
    svr_id: str
    is_sender: bool
    is_group: bool
    mentioned_me: bool
    sender_name: str
    msg_type: str
    text: str
    quote: dict[str, Any] | None
    media: dict[str, Any] | None
    send_kw: dict[str, Any]


HandlerFn = Callable[["BridgeCore", InboundMessageContext], Awaitable[None]]


async def _try_send_self_html(
    core: BridgeCore,
    ctx: InboundMessageContext,
    user_rendered_html: str,
    *,
    snippet_text: str = "",
    link_preview: bool = False,
    reply_to_override: int | None = None,
    use_reply_override: bool = False,
) -> bool:
    """Attempt right-aligned `self.user` delivery for a mobile/self-sent HTML message."""
    if not (ctx.is_sender and core._can_send_as_user(need_file=False)):
        return False
    if use_reply_override:
        user_reply_to = reply_to_override
    else:
        user_reply_to, _ = core._resolve_user_reply_target(
            thread_id=ctx.thread_id,
            tg_chat=ctx.tg_chat,
            tg_topic=ctx.tg_topic,
            quote=ctx.quote,
            bot_reply_to=ctx.reply_to,
            bot_quote_mapped=ctx.quote_mapped,
        )
    silent = bool(ctx.send_kw.get("silent", False))
    try:
        sent = await core._send_user_html_chunked(
            ctx.tg_chat,
            user_rendered_html,
            reply_to=user_reply_to,
            silent=silent,
            link_preview=link_preview,
        )
    except Exception as exc:
        if is_topic_deleted_error(exc) or is_transient_error(exc):
            raise
        log.debug("Could not send mobile HTML message via user client (%s); falling back to bot", exc)
        return False
    core._record_user_card_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name="我",
        snippet_text=snippet_text,
    )
    return True


async def _handle_text(core: BridgeCore, ctx: InboundMessageContext) -> None:
    extracted_link = extract_text_link(ctx.text)
    if extracted_link is not None:
        await core._deliver_link(
            link=extracted_link,
            data=ctx.data,
            thread_id=ctx.thread_id,
            tg_chat=ctx.tg_chat,
            tg_topic=ctx.tg_topic,
            send_kw=ctx.send_kw,
            quote=ctx.quote,
            quote_mapped=ctx.quote_mapped,
            mentioned_me=ctx.mentioned_me,
            user_note=str(extracted_link.get("note") or ""),
        )
        return

    if ctx.is_sender and core._can_send_as_user(need_file=False):
        user_reply_to, user_quote_mapped = core._resolve_user_reply_target(
            thread_id=ctx.thread_id,
            tg_chat=ctx.tg_chat,
            tg_topic=ctx.tg_topic,
            quote=ctx.quote,
            bot_reply_to=ctx.reply_to,
            bot_quote_mapped=ctx.quote_mapped,
        )
        user_rendered = format_text_message(
            ctx.text,
            sender_name="",
            is_group=False,
            is_sender=False,
            mentioned_me=False,
            quote=ctx.quote,
            quote_mapped=user_quote_mapped,
        )
        if await _try_send_self_html(
            core,
            ctx,
            user_rendered,
            snippet_text=ctx.text,
            reply_to_override=user_reply_to,
            use_reply_override=True,
        ):
            return

    rendered = format_text_message(
        ctx.text,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
        quote=ctx.quote,
        quote_mapped=ctx.quote_mapped,
    )
    sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=ctx.text,
    )


async def _handle_image(core: BridgeCore, ctx: InboundMessageContext) -> None:
    await core._deliver_media_item(
        data=ctx.data,
        thread_id=ctx.thread_id,
        tg_chat=ctx.tg_chat,
        tg_topic=ctx.tg_topic,
        send_kw=ctx.send_kw,
        fallback_label="[图片]",
        force_document=False,
        quote_mapped=ctx.quote_mapped,
        mentioned_me=ctx.mentioned_me,
    )


async def _handle_voice(core: BridgeCore, ctx: InboundMessageContext) -> None:
    await core._deliver_voice(
        data=ctx.data,
        thread_id=ctx.thread_id,
        tg_chat=ctx.tg_chat,
        tg_topic=ctx.tg_topic,
        send_kw=ctx.send_kw,
        mentioned_me=ctx.mentioned_me,
    )


async def _handle_video_or_file(core: BridgeCore, ctx: InboundMessageContext) -> None:
    await core._deliver_media_item(
        data=ctx.data,
        thread_id=ctx.thread_id,
        tg_chat=ctx.tg_chat,
        tg_topic=ctx.tg_topic,
        send_kw=ctx.send_kw,
        fallback_label="[视频]" if ctx.msg_type == "video" else "[文件]",
        force_document=(ctx.msg_type == "file"),
        quote_mapped=ctx.quote_mapped,
        mentioned_me=ctx.mentioned_me,
    )


async def _handle_sticker(core: BridgeCore, ctx: InboundMessageContext) -> None:
    await core._deliver_sticker(
        data=ctx.data,
        thread_id=ctx.thread_id,
        tg_chat=ctx.tg_chat,
        tg_topic=ctx.tg_topic,
        send_kw=ctx.send_kw,
        mentioned_me=ctx.mentioned_me,
        quote=ctx.quote,
        quote_mapped=ctx.quote_mapped,
    )


async def _handle_link(core: BridgeCore, ctx: InboundMessageContext) -> None:
    link = ctx.data.get("link") if isinstance(ctx.data.get("link"), dict) else {"url": ctx.text, "title": ctx.text}
    await core._deliver_link(
        link=link,
        data=ctx.data,
        thread_id=ctx.thread_id,
        tg_chat=ctx.tg_chat,
        tg_topic=ctx.tg_topic,
        send_kw=ctx.send_kw,
        quote=ctx.quote,
        quote_mapped=ctx.quote_mapped,
        mentioned_me=ctx.mentioned_me,
    )


async def _handle_chat_history(core: BridgeCore, ctx: InboundMessageContext) -> None:
    ch = (
        ctx.data.get("chat_history")
        if isinstance(ctx.data.get("chat_history"), dict)
        else {"title": "聊天记录", "desc": ctx.text, "items": []}
    )
    hist_key = ctx.msg_uid or (f"{ctx.thread_id}:{ctx.svr_id}" if ctx.svr_id else "")
    hid = (
        core.store.history_id(
            hist_key,
            ctx.thread_id,
            ctx.svr_id,
            source_json=json.dumps(ch, ensure_ascii=False),
        )
        if hist_key
        else ""
    )
    hist_url = ""
    hist_buttons: list[list[Any]] | None = None
    if core.reader.enabled and hid:
        bot_uname = await core._get_bot_username()
        hist_url = core.reader.build_history_url(hid, bot_username=bot_uname) or ""
        if hist_url:
            hist_buttons = [[Button.url("📜 查看聊天记录", hist_url)]]
            ctx.send_kw["buttons"] = hist_buttons

    short_hdr = format_sender_header(
        ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
    ).rstrip("\n") or None

    sent = None
    sent_by_user = False
    card_png: bytes | None = None
    card_title = localize_chat_history_title(convert_wechat_emojis(str(ch.get("title") or "聊天记录")))
    if core.config.render_image_cards:
        items = ch.get("items") if isinstance(ch.get("items"), list) else []
        preview_lines: list[str] = []
        if items:
            for it in items[:6]:
                if isinstance(it, dict):
                    who = str(it.get("sender") or "").strip()
                    body = localize_chat_history_text(convert_wechat_emojis(str(it.get("content") or "").strip()))
                    line = f"{who}: {body}" if (who and body) else (body or who)
                    if line:
                        preview_lines.append(line)
        else:
            for ln in str(ch.get("desc") or "").splitlines():
                clean_ln = localize_chat_history_text(convert_wechat_emojis(ln.strip()))
                if clean_ln:
                    preview_lines.append(clean_ln)

        card_png = await asyncio.to_thread(
            render_chat_history_card,
            title=card_title,
            preview_lines=preview_lines[:6],
            item_count=len(items),
        )

    if ctx.is_sender and core._can_send_as_user(need_file=True) and card_png is not None:
        u_quote = format_quote_blockquote(ctx.quote).rstrip("\n") if (ctx.quote and not ctx.quote_mapped) else ""
        silent = bool(ctx.send_kw.get("silent", False))
        inline_ok = False
        if hist_buttons:
            inline_ok, inline_msg = await core._send_user_inline_card(
                ctx.tg_chat,
                card_png=card_png,
                caption_html=u_quote,
                buttons=hist_buttons,
                title=card_title,
                reply_to=ctx.reply_to,
                silent=silent,
                file_name="chat_history_card.png",
            )
            if inline_ok:
                sent = inline_msg
                sent_by_user = True
        if not inline_ok:
            link_html = f'<a href="{escape_html(hist_url)}"><b>📜 查看聊天记录</b></a>' if hist_url else ""
            u_cap = "\n".join(p for p in (u_quote, link_html) if p).strip()
            img_buf = io.BytesIO(card_png)
            img_buf.name = "chat_history_card.png"
            try:
                sent = await core._send_as_user_guarded(
                    ctx.tg_chat,
                    lambda: core.user.send_file(
                        ctx.tg_chat,
                        img_buf,
                        caption=u_cap or None,
                        parse_mode="html",
                        reply_to=ctx.reply_to,
                        silent=silent,
                        force_document=False,
                    ),
                    has_media=True,
                    html_text=u_cap,
                    url=hist_url,
                )
                sent_by_user = True
            except Exception as exc:
                log.debug("Could not send outgoing chat-history card via user client (%s); falling back to bot", exc)

    if sent is None and not sent_by_user and card_png is not None:
        card_caption = core._build_card_caption(
            sender_name=ctx.sender_name,
            is_group=ctx.is_group,
            is_sender=ctx.is_sender,
            mentioned_me=ctx.mentioned_me,
            quote=ctx.quote,
            quote_mapped=ctx.quote_mapped,
        )
        img_buf = io.BytesIO(card_png)
        img_buf.name = "chat_history_card.png"
        sent = await send_media_with_safe_caption(
            core.bot,
            ctx.tg_chat,
            img_buf,
            caption=card_caption,
            short_header=short_hdr,
            **ctx.send_kw,
        )

    if (sent is not None or sent_by_user) and card_png is not None and not core.reader.enabled:
        html_bytes = render_chat_history_html(ch)
        doc_buf = io.BytesIO(html_bytes)
        doc_buf.name = chat_history_filename(ch)
        reply_id = getattr(sent, "id", None) or ctx.reply_to
        if sent_by_user and core._can_send_as_user(need_file=True):
            with contextlib.suppress(Exception):
                await core._send_as_user_guarded(
                    ctx.tg_chat,
                    lambda: core.user.send_file(
                        ctx.tg_chat,
                        doc_buf,
                        silent=True,
                        force_document=True,
                        reply_to=reply_id,
                    ),
                    has_media=True,
                )
        else:
            doc_kw: dict[str, Any] = {"silent": True, "force_document": True}
            if reply_id:
                doc_kw["reply_to"] = reply_id
            await core.bot.send_file(ctx.tg_chat, doc_buf, **doc_kw)

    if sent is None and not sent_by_user:
        summary = format_chat_history_summary(
            ch,
            sender_name=ctx.sender_name,
            is_group=ctx.is_group,
            is_sender=ctx.is_sender,
            mentioned_me=ctx.mentioned_me,
        )
        html_bytes = render_chat_history_html(ch)
        fname = chat_history_filename(ch)
        buf = io.BytesIO(html_bytes)
        buf.name = fname
        sent = await send_media_with_safe_caption(
            core.bot,
            ctx.tg_chat,
            buf,
            caption=summary,
            short_header=short_hdr,
            force_document=True,
            **ctx.send_kw,
        )

    if sent_by_user:
        core._record_user_card_msg(
            sent,
            tg_chat=ctx.tg_chat,
            thread_id=ctx.thread_id,
            msg_uid=ctx.msg_uid,
            svr_id=ctx.svr_id,
            sender_name="我",
            snippet_text=str(ch.get("title") or "[聊天记录]"),
        )
    else:
        core._record_tg_msg(
            sent,
            tg_chat=ctx.tg_chat,
            thread_id=ctx.thread_id,
            msg_uid=ctx.msg_uid,
            svr_id=ctx.svr_id,
            sender_name=ctx.sender_name,
            snippet_text=str(ch.get("title") or "[聊天记录]"),
        )


def _contact_card_copyable_html(card: dict[str, Any]) -> str:
    """Return a minimal copyable WeChat ID / account caption line if the contact card exposes one."""
    alias = " ".join(str(card.get("alias") or "").split())
    if alias:
        return f"微信号：<code>{escape_html(alias)}</code>"
    wxid = " ".join(str(card.get("wxid") or card.get("username") or "").split())
    if wxid and not wxid.startswith(("wxid_", "gh_", "v3_")) and "@" not in wxid:
        return f"账号：<code>{escape_html(wxid)}</code>"
    return ""


async def _handle_card(core: BridgeCore, ctx: InboundMessageContext) -> None:
    card = ctx.data.get("card") if isinstance(ctx.data.get("card"), dict) else {}
    short_hdr = format_sender_header(
        ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
    ).rstrip("\n") or None
    card_png: bytes | None = None
    if core.config.render_image_cards:
        card_wxid = str(card.get("wxid") or card.get("username") or "").strip()
        card_kind = str(card.get("card_kind") or "").strip().lower() or None
        is_oa_card = bool(card.get("is_official")) or card_wxid.startswith("gh_")
        avatar_bytes = await core._fetch_contact_avatar_bytes(
            card_wxid,
            fallback_url=str(card.get("avatar_url") or ""),
        )
        card_png = await asyncio.to_thread(
            render_contact_card,
            nickname=convert_wechat_emojis(str(card.get("nickname") or "")),
            wxid=card_wxid or None,
            alias=str(card.get("alias") or "") or None,
            is_official=is_oa_card,
            card_kind=card_kind,
            organization=str(card.get("organization") or "") or None,
            cert_info=str(card.get("cert_info") or "") or None,
            signature=convert_wechat_emojis(str(card.get("signature") or card.get("desc") or "")) or None,
            region=str(card.get("region") or "") or None,
            avatar_bytes=avatar_bytes,
        )

    copyable_html = _contact_card_copyable_html(card)
    snippet = str(card.get("nickname") or "[名片]")
    if ctx.is_sender and card_png is not None and core._can_send_as_user(need_file=True):
        user_reply_to, user_quote_mapped = core._resolve_user_reply_target(
            thread_id=ctx.thread_id,
            tg_chat=ctx.tg_chat,
            tg_topic=ctx.tg_topic,
            quote=ctx.quote,
            bot_reply_to=ctx.reply_to,
            bot_quote_mapped=ctx.quote_mapped,
        )
        u_cap = core._build_card_caption(
            sender_name="",
            is_group=False,
            is_sender=False,
            mentioned_me=False,
            quote=ctx.quote,
            quote_mapped=user_quote_mapped,
            extra_html=copyable_html,
        )
        buf = io.BytesIO(card_png)
        buf.name = "contact_card.png"
        try:
            sent_u = await core._send_user_media_with_safe_caption(
                ctx.tg_chat,
                buf,
                caption=u_cap,
                reply_to=user_reply_to,
                silent=bool(ctx.send_kw.get("silent", False)),
            )
            core._record_user_card_msg(
                sent_u,
                tg_chat=ctx.tg_chat,
                thread_id=ctx.thread_id,
                msg_uid=ctx.msg_uid,
                svr_id=ctx.svr_id,
                sender_name="我",
                snippet_text=snippet,
            )
            return
        except Exception as exc:
            if is_topic_deleted_error(exc) or is_transient_error(exc):
                raise
            log.debug("Could not send mobile contact card via user client (%s); falling back to bot", exc)

    sent = None
    if card_png is not None:
        card_caption = core._build_card_caption(
            sender_name=ctx.sender_name,
            is_group=ctx.is_group,
            is_sender=ctx.is_sender,
            mentioned_me=ctx.mentioned_me,
            quote=ctx.quote,
            quote_mapped=ctx.quote_mapped,
            extra_html=copyable_html,
        )
        buf = io.BytesIO(card_png)
        buf.name = "contact_card.png"
        sent = await send_media_with_safe_caption(
            core.bot,
            ctx.tg_chat,
            buf,
            caption=card_caption,
            short_header=short_hdr,
            **ctx.send_kw,
        )

    if sent is None:
        if ctx.is_sender:
            u_rendered = format_contact_card(
                card,
                sender_name="",
                is_group=False,
                is_sender=False,
                mentioned_me=False,
            )
            if await _try_send_self_html(core, ctx, u_rendered, snippet_text=snippet):
                return
        rendered = format_contact_card(
            card,
            sender_name=ctx.sender_name,
            is_group=ctx.is_group,
            is_sender=ctx.is_sender,
            mentioned_me=ctx.mentioned_me,
        )
        sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=snippet,
    )


async def _handle_location(core: BridgeCore, ctx: InboundMessageContext) -> None:
    loc = ctx.data.get("location") if isinstance(ctx.data.get("location"), dict) else {}
    lat, lng = loc.get("lat"), loc.get("lng")
    snippet = str(loc.get("poi_name") or loc.get("label") or "[位置]")

    if ctx.is_sender:
        user_reply_to, _ = core._resolve_user_reply_target(
            thread_id=ctx.thread_id,
            tg_chat=ctx.tg_chat,
            tg_topic=ctx.tg_topic,
            quote=ctx.quote,
            bot_reply_to=ctx.reply_to,
            bot_quote_mapped=ctx.quote_mapped,
        )
        silent = bool(ctx.send_kw.get("silent", False))
        if lat is not None and lng is not None and core._can_send_as_user(need_file=True):
            venue_pair = build_location_venue(loc, sender_prefix="")
            try:
                if venue_pair is not None:
                    v_title, v_addr = venue_pair
                    venue = types.InputMediaVenue(
                        geo_point=types.InputGeoPoint(lat=float(lat), long=float(lng)),
                        title=v_title,
                        address=v_addr,
                        provider="",
                        venue_id="",
                        venue_type="",
                    )
                    u_kw: dict[str, Any] = {"silent": silent}
                    if user_reply_to is not None:
                        u_kw["reply_to"] = user_reply_to
                    sent_u = await core._send_as_user_guarded(
                        ctx.tg_chat,
                        lambda: core.user.send_file(ctx.tg_chat, venue, **u_kw),
                        has_media=True,
                    )
                else:
                    geo = types.InputMediaGeoPoint(types.InputGeoPoint(lat=float(lat), long=float(lng)))
                    u_rendered = format_location(
                        loc,
                        sender_name="",
                        is_group=False,
                        is_sender=False,
                        mentioned_me=False,
                    )
                    sent_u = await core._send_user_media_with_safe_caption(
                        ctx.tg_chat,
                        geo,
                        caption=u_rendered,
                        reply_to=user_reply_to,
                        silent=silent,
                    )
                core._record_user_card_msg(
                    sent_u,
                    tg_chat=ctx.tg_chat,
                    thread_id=ctx.thread_id,
                    msg_uid=ctx.msg_uid,
                    svr_id=ctx.svr_id,
                    sender_name="我",
                    snippet_text=snippet,
                )
                return
            except Exception as exc:
                if is_topic_deleted_error(exc) or is_transient_error(exc):
                    raise
                log.debug("Could not send mobile location via user client (%s); falling back to bot", exc)
        elif lat is None or lng is None:
            u_rendered = format_location(
                loc,
                sender_name="",
                is_group=False,
                is_sender=False,
                mentioned_me=False,
            )
            if await _try_send_self_html(
                core,
                ctx,
                u_rendered,
                snippet_text=snippet,
                reply_to_override=user_reply_to,
                use_reply_override=True,
            ):
                return

    rendered = format_location(
        loc,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
    )
    if lat is not None and lng is not None:
        if ctx.is_sender:
            sender_prefix = "我: "
        elif ctx.mentioned_me:
            sender_prefix = f"🔔@我 · {ctx.sender_name or '群成员'}: "
        elif ctx.is_group and ctx.sender_name:
            sender_prefix = f"{ctx.sender_name}: "
        else:
            sender_prefix = ""

        venue_pair = build_location_venue(loc, sender_prefix=sender_prefix)
        if venue_pair is not None:
            v_title, v_addr = venue_pair
            venue = types.InputMediaVenue(
                geo_point=types.InputGeoPoint(lat=float(lat), long=float(lng)),
                title=v_title,
                address=v_addr,
                provider="",
                venue_id="",
                venue_type="",
            )
            venue_kw = {k: v for k, v in ctx.send_kw.items() if k != "parse_mode"}
            sent = await core.bot.send_file(ctx.tg_chat, venue, **venue_kw)
        else:
            geo = types.InputMediaGeoPoint(types.InputGeoPoint(lat=float(lat), long=float(lng)))
            sent = await send_media_with_safe_caption(core.bot, ctx.tg_chat, geo, caption=rendered, **ctx.send_kw)
    else:
        sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=snippet,
    )


async def _handle_pat(core: BridgeCore, ctx: InboundMessageContext) -> None:
    sent = await send_html_chunked(core.bot, ctx.tg_chat, format_pat(ctx.text), **ctx.send_kw)
    core._record_tg_msg(sent, tg_chat=ctx.tg_chat, thread_id=ctx.thread_id, msg_uid=ctx.msg_uid, svr_id=ctx.svr_id)


def _first_sent_tg_msg_id(sent: Any) -> int:
    primary = sent[0] if isinstance(sent, list) and sent else sent
    mid = getattr(primary, "id", None)
    return int(mid) if isinstance(mid, int) and mid > 0 else 0


def _stable_pay_card_id(
    kind: str,
    thread_id: str,
    svr_id: str,
    msg_uid: str,
    tg_chat: int = 0,
    tg_msg_id: int = 0,
) -> str:
    import hashlib

    anchor = (svr_id or "").strip() if (svr_id or "").strip() not in ("", "0") else (msg_uid or "").strip()
    if not anchor and tg_chat and tg_msg_id:
        anchor = f"{tg_chat}:{tg_msg_id}"
    basis = f"{kind}|{thread_id}|{anchor}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:20]


async def _handle_transfer(core: BridgeCore, ctx: InboundMessageContext) -> None:
    import tg_bridge.core as _core_mod

    payment = ctx.data.get("payment") if isinstance(ctx.data.get("payment"), dict) else {}
    rendered = format_transfer(
        ctx.text,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        payment=payment,
    )
    claimable = bool(payment.get("claimable")) if "claimable" in payment else bool(not ctx.is_group and not ctx.is_sender)
    hints = [
        str(x)
        for x in (payment.get("feedesc"), payment.get("memo"), payment.get("title"), ctx.text)
        if str(x or "").strip()
    ]
    amount_text = str(payment.get("feedesc") or payment.get("amount") or "").strip()
    raw_memo = convert_wechat_emojis(str(payment.get("memo") or payment.get("pay_memo") or ctx.text or "").strip())
    memo_text = "" if raw_memo in ("[转账]", "[微信转账]", amount_text) else raw_memo
    pay_status = str(payment.get("status") or "pending").strip().lower()
    transfer_id = str(payment.get("transfer_id") or "").strip()
    short_hdr = format_sender_header(
        ctx.sender_name, is_group=ctx.is_group, is_sender=ctx.is_sender, mentioned_me=ctx.mentioned_me
    ).rstrip("\n") or None

    sent = None
    sent_by_user = False
    sent_as_image_card = False
    claim_tok = ""
    saved_hdr_caption = ""
    card_png: bytes | None = None
    if core.config.render_image_cards:
        card_png = await asyncio.to_thread(
            render_transfer_card,
            amount_text=amount_text or None,
            status=pay_status,
            outgoing=ctx.is_sender,
            memo=memo_text or None,
        )

    if ctx.is_sender and not claimable and card_png is not None and core._can_send_as_user(need_file=True):
        u_cap = format_quote_blockquote(ctx.quote).rstrip("\n") if (ctx.quote and not ctx.quote_mapped) else ""
        buf = io.BytesIO(card_png)
        buf.name = "transfer_card.png"
        try:
            sent = await core._send_as_user_guarded(
                ctx.tg_chat,
                lambda: core.user.send_file(
                    ctx.tg_chat,
                    buf,
                    caption=u_cap or None,
                    parse_mode="html",
                    reply_to=ctx.reply_to,
                    silent=bool(ctx.send_kw.get("silent", False)),
                    force_document=False,
                ),
                has_media=True,
                html_text=u_cap,
            )
            sent_by_user = True
            sent_as_image_card = True
            saved_hdr_caption = u_cap
        except Exception as exc:
            log.debug("Could not send outgoing transfer card via user client (%s); falling back to bot", exc)

    if sent is None and not sent_by_user and card_png is not None:
        hdr_caption = core._build_card_caption(
            sender_name=ctx.sender_name,
            is_group=ctx.is_group,
            is_sender=ctx.is_sender,
            mentioned_me=ctx.mentioned_me,
            quote=ctx.quote,
            quote_mapped=ctx.quote_mapped,
        )
        saved_hdr_caption = hdr_caption or ""
        if claimable:
            claim_tok = core._register_pay_claim_token(
                thread_id=ctx.thread_id,
                kind="transfer",
                svr_id=ctx.svr_id,
                msg_uid=ctx.msg_uid,
                hint_texts=hints,
                base_html=rendered,
                card_meta={
                    "is_image_card": True,
                    "amount_text": amount_text,
                    "memo": memo_text,
                    "outgoing": ctx.is_sender,
                    "header_html": hdr_caption or "",
                },
            )
            ctx.send_kw["buttons"] = [[Button.inline("💸 确认收款", f"{_core_mod.PAY_CALLBACK_PREFIX}{claim_tok}")]]
        buf = io.BytesIO(card_png)
        buf.name = "transfer_card.png"
        sent = await send_media_with_safe_caption(
            core.bot,
            ctx.tg_chat,
            buf,
            caption=hdr_caption,
            short_header=short_hdr,
            **ctx.send_kw,
        )
        sent_as_image_card = True

    if sent is None and not sent_by_user:
        if ctx.is_sender and not claimable and core._can_send_as_user(need_file=False):
            u_text = format_transfer(
                ctx.text,
                sender_name=ctx.sender_name,
                is_group=False,
                is_sender=False,
                payment=payment,
            )
            try:
                sent = await core._send_as_user_guarded(
                    ctx.tg_chat,
                    lambda: core.user.send_message(
                        ctx.tg_chat,
                        u_text,
                        parse_mode="html",
                        reply_to=ctx.reply_to,
                        silent=bool(ctx.send_kw.get("silent", False)),
                        link_preview=False,
                    ),
                    has_media=False,
                    html_text=u_text,
                )
                sent_by_user = True
            except Exception as exc:
                log.debug("Could not send outgoing transfer text via user client (%s); falling back to bot", exc)
        if sent is None and not sent_by_user:
            if claimable:
                claim_tok = core._register_pay_claim_token(
                    thread_id=ctx.thread_id,
                    kind="transfer",
                    svr_id=ctx.svr_id,
                    msg_uid=ctx.msg_uid,
                    hint_texts=hints,
                    base_html=rendered,
                )
                ctx.send_kw["buttons"] = [[Button.inline("💸 确认收款", f"{_core_mod.PAY_CALLBACK_PREFIX}{claim_tok}")]]
            sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)

    if sent_by_user:
        core._record_user_card_msg(
            sent,
            tg_chat=ctx.tg_chat,
            thread_id=ctx.thread_id,
            msg_uid=ctx.msg_uid,
            svr_id=ctx.svr_id,
            sender_name="我",
            snippet_text=amount_text or "[微信转账]",
        )
    else:
        core._record_tg_msg(sent, tg_chat=ctx.tg_chat, thread_id=ctx.thread_id, msg_uid=ctx.msg_uid, svr_id=ctx.svr_id)

    sent_msg_id = _first_sent_tg_msg_id(sent)
    if pay_status in ("", "pending", "pending_delayed") and sent_msg_id > 0:
        cid = _stable_pay_card_id("transfer", ctx.thread_id, ctx.svr_id, ctx.msg_uid, ctx.tg_chat, sent_msg_id)
        core.store.save_pay_card(
            {
                "card_id": cid,
                "kind": "transfer",
                "thread_id": ctx.thread_id,
                "tg_chat": ctx.tg_chat,
                "tg_msg_id": sent_msg_id,
                "side": "user" if sent_by_user else "bot",
                "via_inline": False,
                "inline_msg_json": "",
                "svr_id": ctx.svr_id,
                "msg_uid": ctx.msg_uid,
                "transfer_id": transfer_id,
                "send_id": "",
                "is_sender": ctx.is_sender,
                "is_group": ctx.is_group,
                "is_image_card": sent_as_image_card,
                "status": pay_status or "pending",
                "claim_tok": claim_tok,
                "card_meta": {
                    "amount_text": amount_text,
                    "memo": memo_text,
                    "outgoing": ctx.is_sender,
                    "header_html": saved_hdr_caption,
                    "raw_text": ctx.text,
                    "sender_name": ctx.sender_name,
                },
            }
        )
    elif pay_status in ("accepted", "accepted_delayed", "rejected", "expired") and transfer_id:
        await core.sync_bridged_payment_card(
            kind="transfer",
            status=pay_status,
            thread_id=ctx.thread_id,
            transfer_id=transfer_id,
        )


async def _handle_red_packet(core: BridgeCore, ctx: InboundMessageContext) -> None:
    import tg_bridge.core as _core_mod

    payment = ctx.data.get("payment") if isinstance(ctx.data.get("payment"), dict) else {}
    rendered = format_red_packet(
        ctx.text,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        payment=payment,
    )
    claimable = bool(payment.get("claimable")) if "claimable" in payment else bool(not ctx.is_group and not ctx.is_sender)
    hints = [str(x) for x in (payment.get("title"), ctx.text) if str(x or "").strip()]
    raw_rp_title = convert_wechat_emojis(str(payment.get("title") or payment.get("wishing") or ctx.text or "").strip())
    rp_title = "" if raw_rp_title in ("[红包]", "[微信红包]") else raw_rp_title
    rp_status = str(payment.get("status") or "unopened").strip().lower()
    send_id = str(payment.get("send_id") or "").strip()
    short_hdr = format_sender_header(
        ctx.sender_name, is_group=ctx.is_group, is_sender=ctx.is_sender, mentioned_me=ctx.mentioned_me
    ).rstrip("\n") or None

    pre_card_id = _stable_pay_card_id("red_packet", ctx.thread_id, ctx.svr_id, ctx.msg_uid)
    sent = None
    sent_by_user = False
    sent_via_inline = False
    sent_as_image_card = False
    claim_tok = ""
    saved_hdr_caption = ""
    card_png: bytes | None = None
    if core.config.render_image_cards:
        card_png = await asyncio.to_thread(
            render_red_packet_card,
            title=rp_title or None,
            status=rp_status,
            is_group=ctx.is_group,
        )

    if ctx.is_sender and card_png is not None and core._can_send_as_user(need_file=True):
        u_cap = format_quote_blockquote(ctx.quote).rstrip("\n") if (ctx.quote and not ctx.quote_mapped) else ""
        silent = bool(ctx.send_kw.get("silent", False))
        if claimable:
            claim_tok = core._register_pay_claim_token(
                thread_id=ctx.thread_id,
                kind="red_packet",
                svr_id=ctx.svr_id,
                msg_uid=ctx.msg_uid,
                hint_texts=hints,
                base_html=rendered,
                card_meta={
                    "is_image_card": True,
                    "title": rp_title,
                    "is_group": ctx.is_group,
                    "header_html": u_cap,
                },
            )
            rp_btns = [[Button.inline("🧧 拆开红包", f"{_core_mod.PAY_CALLBACK_PREFIX}{claim_tok}")]]
            inline_ok, inline_msg = await core._send_user_inline_card(
                ctx.tg_chat,
                card_png=card_png,
                caption_html=u_cap,
                buttons=rp_btns,
                title=rp_title or "微信红包",
                reply_to=ctx.reply_to,
                silent=silent,
                file_name="red_packet_card.png",
                pay_card_id=pre_card_id,
            )
            if inline_ok:
                sent = inline_msg
                sent_by_user = True
                sent_via_inline = True
                sent_as_image_card = True
                saved_hdr_caption = u_cap
        else:
            buf = io.BytesIO(card_png)
            buf.name = "red_packet_card.png"
            try:
                sent = await core._send_as_user_guarded(
                    ctx.tg_chat,
                    lambda: core.user.send_file(
                        ctx.tg_chat,
                        buf,
                        caption=u_cap or None,
                        parse_mode="html",
                        reply_to=ctx.reply_to,
                        silent=silent,
                        force_document=False,
                    ),
                    has_media=True,
                    html_text=u_cap,
                )
                sent_by_user = True
                sent_as_image_card = True
                saved_hdr_caption = u_cap
            except Exception as exc:
                log.debug("Could not send outgoing red-packet card via user client (%s); falling back to bot", exc)

    if sent is None and not sent_by_user and card_png is not None:
        hdr_caption = core._build_card_caption(
            sender_name=ctx.sender_name,
            is_group=ctx.is_group,
            is_sender=ctx.is_sender,
            mentioned_me=ctx.mentioned_me,
            quote=ctx.quote,
            quote_mapped=ctx.quote_mapped,
        )
        saved_hdr_caption = hdr_caption or ""
        if claimable:
            claim_tok = core._register_pay_claim_token(
                thread_id=ctx.thread_id,
                kind="red_packet",
                svr_id=ctx.svr_id,
                msg_uid=ctx.msg_uid,
                hint_texts=hints,
                base_html=rendered,
                card_meta={
                    "is_image_card": True,
                    "title": rp_title,
                    "is_group": ctx.is_group,
                    "header_html": hdr_caption or "",
                },
            )
            ctx.send_kw["buttons"] = [[Button.inline("🧧 拆开红包", f"{_core_mod.PAY_CALLBACK_PREFIX}{claim_tok}")]]
        buf = io.BytesIO(card_png)
        buf.name = "red_packet_card.png"
        sent = await send_media_with_safe_caption(
            core.bot,
            ctx.tg_chat,
            buf,
            caption=hdr_caption,
            short_header=short_hdr,
            **ctx.send_kw,
        )
        sent_as_image_card = True

    if sent is None and not sent_by_user:
        if ctx.is_sender and not claimable and core._can_send_as_user(need_file=False):
            u_text = format_red_packet(
                ctx.text,
                sender_name=ctx.sender_name,
                is_group=False,
                is_sender=False,
                payment=payment,
            )
            try:
                sent = await core._send_as_user_guarded(
                    ctx.tg_chat,
                    lambda: core.user.send_message(
                        ctx.tg_chat,
                        u_text,
                        parse_mode="html",
                        reply_to=ctx.reply_to,
                        silent=bool(ctx.send_kw.get("silent", False)),
                        link_preview=False,
                    ),
                    has_media=False,
                    html_text=u_text,
                )
                sent_by_user = True
            except Exception as exc:
                log.debug("Could not send outgoing red-packet text via user client (%s); falling back to bot", exc)
        if sent is None and not sent_by_user:
            if claimable:
                claim_tok = core._register_pay_claim_token(
                    thread_id=ctx.thread_id,
                    kind="red_packet",
                    svr_id=ctx.svr_id,
                    msg_uid=ctx.msg_uid,
                    hint_texts=hints,
                    base_html=rendered,
                )
                ctx.send_kw["buttons"] = [[Button.inline("🧧 拆开红包", f"{_core_mod.PAY_CALLBACK_PREFIX}{claim_tok}")]]
            sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)

    if sent_by_user:
        core._record_user_card_msg(
            sent,
            tg_chat=ctx.tg_chat,
            thread_id=ctx.thread_id,
            msg_uid=ctx.msg_uid,
            svr_id=ctx.svr_id,
            sender_name="我",
            snippet_text=rp_title or "[微信红包]",
        )
    else:
        core._record_tg_msg(sent, tg_chat=ctx.tg_chat, thread_id=ctx.thread_id, msg_uid=ctx.msg_uid, svr_id=ctx.svr_id)

    sent_msg_id = _first_sent_tg_msg_id(sent)
    if sent_msg_id > 0 or sent_via_inline:
        cid = pre_card_id if (ctx.svr_id or ctx.msg_uid) else _stable_pay_card_id(
            "red_packet", ctx.thread_id, ctx.svr_id, ctx.msg_uid, ctx.tg_chat, sent_msg_id
        )
        inline_json = core._consume_captured_inline_msg(cid) if sent_via_inline else ""
        core.store.save_pay_card(
            {
                "card_id": cid,
                "kind": "red_packet",
                "thread_id": ctx.thread_id,
                "tg_chat": ctx.tg_chat,
                "tg_msg_id": sent_msg_id,
                "side": "user" if sent_by_user else "bot",
                "via_inline": sent_via_inline,
                "inline_msg_json": inline_json,
                "svr_id": ctx.svr_id,
                "msg_uid": ctx.msg_uid,
                "transfer_id": "",
                "send_id": send_id,
                "is_sender": ctx.is_sender,
                "is_group": ctx.is_group,
                "is_image_card": sent_as_image_card,
                "status": rp_status or "unopened",
                "claim_tok": claim_tok,
                "card_meta": {
                    "title": rp_title,
                    "is_group": ctx.is_group,
                    "header_html": saved_hdr_caption,
                    "raw_text": ctx.text,
                    "sender_name": ctx.sender_name,
                },
            }
        )


def _resolve_direct_call_peer_name(core: BridgeCore, ctx: InboundMessageContext) -> str:
    fallback = "" if ctx.is_sender else (ctx.sender_name or "")
    disp = core.contact_display_name(ctx.thread_id, fallback=fallback).strip()
    if disp and disp != ctx.thread_id:
        return disp
    stored = (core.store.thread_title(ctx.thread_id) or core.store.topic_title(ctx.thread_id) or "").strip()
    if stored and stored != ctx.thread_id:
        return stored
    if fallback and fallback != ctx.thread_id:
        return fallback
    return disp or ctx.thread_id or "微信好友"


async def _handle_call(core: BridgeCore, ctx: InboundMessageContext) -> None:
    if not ctx.is_group and await core.calls.try_merge_call_record(ctx.data):
        return

    call_info = ctx.data.get("call") if isinstance(ctx.data.get("call"), dict) else {"text": ctx.text}
    create_time = int(ctx.data.get("create_time") or 0)
    is_direct_peer = bool(
        not ctx.is_group
        and ctx.thread_id
        and not ctx.thread_id.endswith(("@chatroom", "@im.chatroom"))
        and not ctx.thread_id.startswith("gh_")
    )
    peer = (
        _resolve_direct_call_peer_name(core, ctx)
        if is_direct_peer
        else (ctx.sender_name or core.contact_display_name(ctx.thread_id))
    )

    if is_direct_peer:
        base_card_html = core.calls.render_call_record_card(
            peer,
            call_info,
            is_outgoing=ctx.is_sender,
            create_time=create_time,
        )
    else:
        base_card_html = ""

    if ctx.is_sender and is_direct_peer and core._can_send_as_user(need_file=False):
        card_html = base_card_html
        if ctx.quote and not ctx.quote_mapped:
            card_html = f"{format_quote_blockquote(ctx.quote)}{card_html}"
        silent = bool(ctx.send_kw.get("silent", False))
        send_kw_u: dict[str, Any] = {"parse_mode": "html", "link_preview": False, "silent": silent}
        if ctx.reply_to is not None:
            send_kw_u["reply_to"] = ctx.reply_to
        sent_user: Any | None = None
        try:
            sent_user = await core._send_as_user_guarded(
                ctx.tg_chat,
                lambda: core.user.send_message(ctx.tg_chat, card_html, **send_kw_u),
                has_media=False,
                html_text=card_html,
            )
        except Exception as exc:
            log.debug("Could not send outgoing call record via user client (%s); falling back to bot", exc)
            sent_user = None
        if sent_user is not None:
            core._record_user_card_msg(
                sent_user,
                tg_chat=ctx.tg_chat,
                thread_id=ctx.thread_id,
                msg_uid=ctx.msg_uid,
                svr_id=ctx.svr_id,
                sender_name="我",
                snippet_text=str(call_info.get("text") or "[通话]"),
            )
            return

    if is_direct_peer:
        hdr = format_sender_header(
            ctx.sender_name,
            is_group=False,
            is_sender=ctx.is_sender,
            mentioned_me=ctx.mentioned_me,
        )
        quote_prefix = format_quote_blockquote(ctx.quote) if (ctx.quote and not ctx.quote_mapped) else ""
        rendered = f"{hdr}{quote_prefix}{base_card_html}"
    else:
        rendered = format_call_record(
            call_info,
            sender_name=ctx.sender_name,
            is_group=ctx.is_group,
            is_sender=ctx.is_sender,
            mentioned_me=ctx.mentioned_me,
        )

    sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=str(call_info.get("text") or "[通话]"),
    )


async def _handle_channels(core: BridgeCore, ctx: InboundMessageContext) -> None:
    ch_info = ctx.data.get("channels") if isinstance(ctx.data.get("channels"), dict) else {"title": ctx.text}
    is_live = ctx.msg_type == "channels_live"
    rendered = format_channels_card(
        ch_info,
        is_live=is_live,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
    )
    short_hdr = format_sender_header(
        ctx.sender_name, is_group=ctx.is_group, is_sender=ctx.is_sender, mentioned_me=ctx.mentioned_me
    ).rstrip("\n") or None

    sent: Any = None
    thumb_url = str(ch_info.get("thumb_url") or "").strip()
    cover_hit: tuple[bytes, str] | None = None
    media_items = ch_info.get("media_items") if isinstance(ch_info.get("media_items"), list) else []
    if not is_live and core.config.channels_video_inline and ctx.msg_uid and media_items:
        max_bytes = max(1, int(core.config.channels_max_inline_mb)) * 1024 * 1024
        vid_item = next(
            (it for it in media_items if isinstance(it, dict) and it.get("kind") == "video"),
            None,
        )
        if vid_item is not None:
            v_size = int(vid_item.get("size") or 0)
            v_idx = int(vid_item.get("index", 0))
            if v_size <= 0 or v_size <= max_bytes:
                try:
                    v_raw, _v_mime = await core.wechat.channels_media(ctx.msg_uid, v_idx, tier="full")
                    if v_raw and len(v_raw) <= max_bytes:
                        dur_s = int(round(float(vid_item.get("duration_sec") or ch_info.get("duration_sec") or 0)))
                        vw = int(vid_item.get("width") or 0)
                        vh = int(vid_item.get("height") or 0)
                        vthumb_bytes: bytes | None = None

                        vmeta = await _stickers_mod.run_in_media_executor(
                            lambda raw=v_raw: _stickers_mod.extract_video_meta_and_thumb(raw, "channels.mp4")
                        )
                        if vmeta is not None:
                            pw, ph, pdur, p_thumb = vmeta
                            if vw <= 0 or vh <= 0:
                                vw, vh = pw, ph
                            if dur_s <= 0 and pdur > 0:
                                dur_s = int(round(pdur))
                            vthumb_bytes = p_thumb

                        if vthumb_bytes is None and thumb_url.startswith(("http://", "https://")):
                            cover_hit = await fetch_link_cover_photo(
                                thumb_url,
                                http_client=core._get_http_client(),
                            )
                            if cover_hit is not None:
                                cmeta = await _stickers_mod.run_in_media_executor(
                                    lambda raw=cover_hit[0]: _stickers_mod.prepare_video_cover_and_thumb(raw)
                                )
                                if cmeta is not None:
                                    cw, ch_h, c_thumb, _c_cover = cmeta
                                    if vw <= 0 or vh <= 0:
                                        vw, vh = cw, ch_h
                                    vthumb_bytes = c_thumb

                        if len(v_raw) > 10 * 1024 * 1024:
                            v_file: Any = await upload_file_fast(
                                core.bot,
                                v_raw,
                                file_name="channels.mp4",
                                workers=core.config.transfer_parallel_connections,
                                part_size=core.config.transfer_part_size_bytes,
                            )
                        else:
                            v_file = io.BytesIO(v_raw)
                            v_file.name = "channels.mp4"

                        v_kw = dict(ctx.send_kw)
                        if vthumb_bytes:
                            tb = io.BytesIO(vthumb_bytes)
                            tb.name = "thumb.jpg"
                            v_kw["thumb"] = tb
                        attrs = [
                            types.DocumentAttributeVideo(
                                duration=max(0, dur_s),
                                w=max(0, vw),
                                h=max(0, vh),
                                supports_streaming=True,
                            )
                        ]
                        sent = await send_media_with_safe_caption(
                            core.bot,
                            ctx.tg_chat,
                            v_file,
                            caption=rendered,
                            short_header=short_hdr,
                            supports_streaming=True,
                            attributes=attrs,
                            **v_kw,
                        )
                    elif v_raw:
                        log.info(
                            "Channels inline video exceeds max_bytes (%d > %d) for msg_uid=%s; falling back to cover",
                            len(v_raw),
                            max_bytes,
                            ctx.msg_uid,
                        )
                except Exception as exc:
                    log.warning(
                        "Channels inline video fetch/send failed for msg_uid=%s idx=%d (%s); falling back to cover",
                        ctx.msg_uid,
                        v_idx,
                        exc,
                    )
        else:
            img_items = [it for it in media_items if isinstance(it, dict) and it.get("kind") == "image"][:10]
            sem = asyncio.Semaphore(4)

            async def _dl_ch_img(pos: int, it: dict[str, Any]) -> io.BytesIO | None:
                async with sem:
                    i_idx = int(it.get("index", pos))
                    try:
                        i_raw, _i_mime = await core.wechat.channels_media(ctx.msg_uid, i_idx, tier="full")
                        if i_raw:
                            bio = io.BytesIO(i_raw)
                            bio.name = f"channels_{pos + 1}.jpg"
                            return bio
                    except Exception as exc:
                        log.warning(
                            "Channels inline image fetch failed for msg_uid=%s idx=%d: %s",
                            ctx.msg_uid,
                            i_idx,
                            exc,
                        )
                return None

            dl_results = await asyncio.gather(*(_dl_ch_img(pos, it) for pos, it in enumerate(img_items)))
            img_bufs = [bio for bio in dl_results if bio is not None]
            if len(img_bufs) >= 2:
                sent_list = await send_media_with_safe_caption(
                    core.bot,
                    ctx.tg_chat,
                    img_bufs,
                    caption=rendered,
                    short_header=short_hdr,
                    **ctx.send_kw,
                )
                sent = sent_list[0] if isinstance(sent_list, list) and sent_list else sent_list
            elif len(img_bufs) == 1:
                sent = await send_media_with_safe_caption(
                    core.bot,
                    ctx.tg_chat,
                    img_bufs[0],
                    caption=rendered,
                    short_header=short_hdr,
                    **ctx.send_kw,
                )

    if sent is None and thumb_url.startswith(("http://", "https://")) and (
        core.config.oa_cover_photo or core.config.render_image_cards
    ):
        if cover_hit is None:
            cover_client = core._get_http_client()
            cover_hit = await fetch_link_cover_photo(thumb_url, http_client=cover_client)
        if cover_hit is not None:
            cover_bytes, cover_name = cover_hit
            buf = io.BytesIO(cover_bytes)
            buf.name = cover_name
            sent = await send_media_with_safe_caption(
                core.bot,
                ctx.tg_chat,
                buf,
                caption=rendered,
                short_header=short_hdr,
                **ctx.send_kw,
            )
    if sent is None:
        sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=str(ch_info.get("title") or ("[视频号直播]" if is_live else "[视频号]")),
    )


async def _handle_group_note(core: BridgeCore, ctx: InboundMessageContext) -> None:
    note = ctx.data.get("note") if isinstance(ctx.data.get("note"), dict) else {"title": "群接龙", "raw": ctx.text}
    snippet = str(note.get("title") or "[群接龙]")
    if ctx.is_sender:
        u_rendered = format_group_note(note, sender_name="", is_group=False, is_sender=False, mentioned_me=False)
        if await _try_send_self_html(core, ctx, u_rendered, snippet_text=snippet):
            return
    rendered = format_group_note(
        note,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
    )
    sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=snippet,
    )


async def _handle_group_announcement(core: BridgeCore, ctx: InboundMessageContext) -> None:
    note = ctx.data.get("note") if isinstance(ctx.data.get("note"), dict) else {"text": ctx.text}
    snippet = str(note.get("text") or "[群公告]")
    if ctx.is_sender:
        u_rendered = format_group_announcement(
            note, sender_name="", is_group=False, is_sender=False, mentioned_me=False
        )
        if await _try_send_self_html(core, ctx, u_rendered, snippet_text=snippet):
            return
    rendered = format_group_announcement(
        note,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
    )
    sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=snippet,
    )


async def _handle_note(core: BridgeCore, ctx: InboundMessageContext) -> None:
    note = ctx.data.get("note") if isinstance(ctx.data.get("note"), dict) else {"title": "收藏笔记", "excerpt": ctx.text}
    snippet = str(note.get("title") or "[收藏笔记]")
    if ctx.is_sender:
        u_rendered = format_favorite_note(note, sender_name="", is_group=False, is_sender=False, mentioned_me=False)
        if await _try_send_self_html(core, ctx, u_rendered, snippet_text=snippet):
            return
    rendered = format_favorite_note(
        note,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
    )
    sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=snippet,
    )


async def _handle_template_notification(core: BridgeCore, ctx: InboundMessageContext) -> None:
    notif = ctx.data.get("note") if isinstance(ctx.data.get("note"), dict) else {"title": ctx.text or "服务通知"}
    rendered = format_template_notification(
        notif,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
    )
    sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=str(notif.get("title") or "[服务通知]"),
    )


async def _handle_split_bill(core: BridgeCore, ctx: InboundMessageContext) -> None:
    payment = ctx.data.get("payment") if isinstance(ctx.data.get("payment"), dict) else None
    snippet = ctx.text or "[群收款]"
    if ctx.is_sender:
        u_rendered = format_split_bill(payment, text=ctx.text, sender_name="", is_group=False, is_sender=False)
        if await _try_send_self_html(core, ctx, u_rendered, snippet_text=snippet):
            return
    rendered = format_split_bill(
        payment,
        text=ctx.text,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
    )
    sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text=snippet,
    )


async def _handle_location_sharing(core: BridgeCore, ctx: InboundMessageContext) -> None:
    if ctx.is_sender:
        u_rendered = format_location_sharing(ctx.text, sender_name="", is_group=False, is_sender=False)
        if await _try_send_self_html(core, ctx, u_rendered, snippet_text="[实时位置共享]"):
            return
    rendered = format_location_sharing(
        ctx.text,
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
    )
    sent = await send_html_chunked(core.bot, ctx.tg_chat, rendered, **ctx.send_kw)
    core._record_tg_msg(
        sent,
        tg_chat=ctx.tg_chat,
        thread_id=ctx.thread_id,
        msg_uid=ctx.msg_uid,
        svr_id=ctx.svr_id,
        sender_name=ctx.sender_name,
        snippet_text="[实时位置共享]",
    )


async def _handle_system(core: BridgeCore, ctx: InboundMessageContext) -> None:
    pay_notice = ctx.data.get("payment_notice")
    if isinstance(pay_notice, dict):
        kind = str(pay_notice.get("kind") or "").strip().lower()
        status = str(pay_notice.get("status") or "").strip().lower()
        if kind in ("red_packet", "transfer") and status:
            is_own = pay_notice.get("is_own_packet")
            claimed_by_self = bool(pay_notice.get("claimed_by_self"))
            sender_filter: bool | None = None
            if is_own is True:
                sender_filter = True
            elif claimed_by_self and not ctx.is_group:
                sender_filter = False
            handled = await core.sync_bridged_payment_card(
                kind=kind,
                status=status,
                thread_id=ctx.thread_id,
                send_id=str(pay_notice.get("send_id") or "").strip(),
                transfer_id=str(pay_notice.get("transfer_id") or "").strip(),
                is_sender=sender_filter,
                treat_already_settled_as_handled=True,
            )
            if handled:
                return

    sent = await send_html_chunked(core.bot, ctx.tg_chat, format_system(ctx.text), **ctx.send_kw)
    core._record_tg_msg(sent, tg_chat=ctx.tg_chat, thread_id=ctx.thread_id, msg_uid=ctx.msg_uid, svr_id=ctx.svr_id)


async def _handle_unknown(core: BridgeCore, ctx: InboundMessageContext) -> None:
    if ctx.is_sender and core._can_send_as_user(need_file=False):
        user_reply_to, user_quote_mapped = core._resolve_user_reply_target(
            thread_id=ctx.thread_id,
            tg_chat=ctx.tg_chat,
            tg_topic=ctx.tg_topic,
            quote=ctx.quote,
            bot_reply_to=ctx.reply_to,
            bot_quote_mapped=ctx.quote_mapped,
        )
        u_fallback = format_text_message(
            ctx.text or f"[{ctx.msg_type}]",
            sender_name="",
            is_group=False,
            is_sender=False,
            mentioned_me=False,
            quote=ctx.quote,
            quote_mapped=user_quote_mapped,
        )
        if ctx.media and ctx.media.get("filename"):
            u_fallback += f"\n📎 <code>{escape_html(str(ctx.media['filename']))}</code>"
        if await _try_send_self_html(
            core,
            ctx,
            u_fallback,
            snippet_text=ctx.text or f"[{ctx.msg_type}]",
            reply_to_override=user_reply_to,
            use_reply_override=True,
        ):
            return
    fallback = format_text_message(
        ctx.text or f"[{ctx.msg_type}]",
        sender_name=ctx.sender_name,
        is_group=ctx.is_group,
        is_sender=ctx.is_sender,
        mentioned_me=ctx.mentioned_me,
        quote=ctx.quote,
        quote_mapped=ctx.quote_mapped,
    )
    if ctx.media and ctx.media.get("filename"):
        fallback += f"\n📎 <code>{escape_html(str(ctx.media['filename']))}</code>"
    sent = await send_html_chunked(core.bot, ctx.tg_chat, fallback, **ctx.send_kw)
    core._record_tg_msg(sent, tg_chat=ctx.tg_chat, thread_id=ctx.thread_id, msg_uid=ctx.msg_uid, svr_id=ctx.svr_id)


MESSAGE_HANDLERS: dict[str, HandlerFn] = {
    "text": _handle_text,
    "image": _handle_image,
    "voice": _handle_voice,
    "video": _handle_video_or_file,
    "file": _handle_video_or_file,
    "sticker": _handle_sticker,
    "link": _handle_link,
    "chat_history": _handle_chat_history,
    "card": _handle_card,
    "location": _handle_location,
    "pat": _handle_pat,
    "transfer": _handle_transfer,
    "red_packet": _handle_red_packet,
    "call": _handle_call,
    "channels": _handle_channels,
    "channels_live": _handle_channels,
    "group_note": _handle_group_note,
    "group_announcement": _handle_group_announcement,
    "note": _handle_note,
    "template_notification": _handle_template_notification,
    "split_bill": _handle_split_bill,
    "location_sharing": _handle_location_sharing,
    "system": _handle_system,
}


class InboundHandlersMixin:
    """Inbound WeChat -> Telegram delivery helpers composed into `BridgeCore`."""

    def _record_tg_msg(
        self,
        sent_msg: Any,
        *,
        tg_chat: int,
        thread_id: str,
        msg_uid: str | None,
        svr_id: str | None,
        sender_name: str = "",
        snippet_text: str = "",
    ) -> None:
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
            self.store.map_message(tg_chat, "bot", mid, thread_id, msg_uid, svr_id)
            if int(tg_chat) < -1000000000000:
                self.store.map_message(tg_chat, "user", mid, thread_id, msg_uid, svr_id)
            if tg_date > 0 and (media_uid or text_hash):
                self.store.index_tg_forward(
                    tg_chat,
                    "bot",
                    mid,
                    tg_date=tg_date,
                    sender_kind="bot",
                    media_uid=media_uid,
                    text_hash=text_hash,
                    wx_thread=thread_id,
                    wx_msg=msg_uid,
                    wx_server=svr_id,
                )

        if snippet_text or sender_name:
            self._remember_snippet_for_side(tg_chat, "bot", mid, sender_name, snippet_text)

        if tg_date > 0 and (media_uid or text_hash):
            self._flush_pending_basic_group_mirrors(
                tg_chat,
                source_side="bot",
                source_msg_id=mid,
                tg_date=tg_date,
                sender_kind="bot",
                media_uid=media_uid,
                text_hash=text_hash,
                wx_thread=thread_id,
                wx_msg=msg_uid,
                wx_server=svr_id,
                sender_name=sender_name,
                snippet_text=snippet_text,
            )

    def _remember_snippet(self, tg_chat: int, tg_msg_id: int, sender_name: str, snippet_text: str) -> None:
        trimmed = (snippet_text or "")[:SNIPPET_MAX_CHARS]
        self._msg_snippets[(int(tg_chat), int(tg_msg_id))] = (sender_name, trimmed)

    @staticmethod
    def _build_card_caption(
        *,
        sender_name: str = "",
        is_group: bool = False,
        is_sender: bool = False,
        mentioned_me: bool = False,
        quote: dict[str, Any] | None = None,
        quote_mapped: bool = False,
        extra_text: str = "",
        extra_html: str = "",
    ) -> str | None:
        parts: list[str] = []
        hdr = format_sender_header(
            sender_name,
            is_group=is_group,
            is_sender=is_sender,
            mentioned_me=mentioned_me,
        ).rstrip("\n")
        if hdr:
            parts.append(hdr)
        if quote and not quote_mapped:
            parts.append(format_quote_blockquote(quote).rstrip("\n"))
        clean_note = (extra_text or "").strip()
        if clean_note:
            parts.append(escape_html(convert_wechat_emojis(clean_note)))
        clean_html = (extra_html or "").strip()
        if clean_html:
            parts.append(clean_html)
        joined = "\n".join(p for p in parts if p).strip()
        return joined or None

    @staticmethod
    def _pick_link_title(link_title: str, cached_title: str) -> str:
        lt = (link_title or "").strip()
        ct = (cached_title or "").strip()
        if (
            ct
            and ct not in _GENERIC_LINK_TITLES
            and (not lt or lt in _GENERIC_LINK_TITLES or lt.endswith("的小红书笔记"))
        ):
            return ct
        return lt or ct

    async def _prepare_xhs_direct_media(self, url: str, dl_cap: int) -> dict[str, Any] | None:
        """Fetch a Xiaohongshu note and download its video or first 10 images for direct native Telegram delivery.

        Returns `None` on any block, timeout, oversize video, or download error so `_deliver_link` falls back
        seamlessly to the standard Xiaohongshu link card.
        """
        if not _xhs_mod.is_note_url(url):
            return None
        try:
            norm = _xhs_mod.normalize_url(url)
        except ValueError:
            return None

        art: _articles_mod.Article | None = None
        cached_art = self.reader.article_cache.get(norm)
        if isinstance(cached_art, _articles_mod.Article) and cached_art.media_kind:
            art = cached_art
        if art is None:
            try:
                with _articles_mod.use_fetcher(self.reader.article_fetcher):
                    fetched = await _articles_mod.fetch_article(norm)
            except _articles_mod.ArticleError as exc:
                log.info("Xiaohongshu direct extract skipped for %s ([%s] %s); falling back to card", url, exc.code, exc)
                return None
            except Exception as exc:
                log.info("Xiaohongshu direct extract failed for %s (%s); falling back to card", url, exc)
                return None
            if not isinstance(fetched, _articles_mod.Article):
                return None
            art = fetched
            self.reader.article_cache.put(norm, art)
            payload = {
                "url": art.url,
                "title": art.title,
                "account": art.account,
                "author": art.author,
                "published": art.published,
                "cover": art.cover,
                "description": art.description,
                "content": art.content,
            }
            with contextlib.suppress(Exception):
                self.store.save_cached_article(norm, payload)
                if art.url and art.url != norm:
                    self.store.save_cached_article(art.url, payload)

        xhs_client = self._get_xhs_http_client()
        use_host_health = self.link_http_client is None
        if art.media_kind == "video" and art.video_urls:
            vid = await _xhs_mod.download_video(art.video_urls, dl_cap, client=xhs_client)
            if vid is None:
                log.info("Xiaohongshu video download failed or exceeded limit for %s; falling back to card", url)
                return None
            cov = (
                await _xhs_mod.download_image(
                    art.cover,
                    fallbacks=art.cover_fallbacks,
                    client=xhs_client,
                    use_host_health=use_host_health,
                )
                if art.cover
                else None
            )
            return {
                "kind": "video",
                "article": art,
                "orig_url": url,
                "media": vid,
                "cover": cov.data if cov is not None else None,
            }

        if art.media_kind == "images" and art.image_urls:
            img_cap = min(dl_cap, _xhs_mod.MAX_IMAGE_BYTES) if dl_cap > 0 else _xhs_mod.MAX_IMAGE_BYTES
            imgs = await _xhs_mod.download_images(
                art.image_urls,
                fallbacks=art.image_fallbacks or None,
                limit=_xhs_mod.MAX_DIRECT_IMAGES,
                max_bytes=img_cap,
                client=xhs_client,
                use_host_health=use_host_health,
            )
            if not imgs:
                log.info("Xiaohongshu image download failed for %s; falling back to card", url)
                return {"kind": "images_failed", "article": art, "orig_url": url}
            return {
                "kind": "images",
                "article": art,
                "orig_url": url,
                "images": imgs,
            }
        return None

    async def _deliver_link(
        self,
        *,
        link: dict[str, Any],
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        tg_topic: int = 0,
        send_kw: dict[str, Any],
        quote: dict[str, Any] | None = None,
        quote_mapped: bool = False,
        mentioned_me: bool = False,
        user_note: str = "",
    ) -> None:
        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        sender_name = str(data.get("sender_name") or "")

        raw_app_type = link.get("app_type")
        app_type = int(raw_app_type) if str(raw_app_type or "").isdigit() else None
        raw_oa_articles = link.get("articles")
        oa_articles = (
            [it for it in raw_oa_articles if isinstance(it, dict)]
            if isinstance(raw_oa_articles, list)
            else []
        )
        mini_program_info = link.get("mini_program") if isinstance(link.get("mini_program"), dict) else None
        is_mini_program = bool((app_type in (33, 36) or mini_program_info is not None) and len(oa_articles) < 2)

        raw_url = "" if is_mini_program else str(link.get("url") or "").strip()
        url = clean_tracking_url(raw_url) or raw_url
        short_hdr = format_sender_header(
            sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me
        ).rstrip("\n") or None

        # Direct native Xiaohongshu video or 1..10 photo album delivery (gracefully falls back to link card on error)
        xhs_direct_images_failed = False
        if self.config.xhs_media_inline and raw_url and _xhs_mod.is_note_url(raw_url):
            max_xhs_bytes = max(1, int(self.config.channels_max_inline_mb)) * 1024 * 1024
            xhs_direct = await self._prepare_xhs_direct_media(raw_url, max_xhs_bytes)
            if isinstance(xhs_direct, dict) and xhs_direct.get("kind") == "images_failed":
                xhs_direct_images_failed = True
                xhs_direct = None
            if xhs_direct is not None:
                xhs_art: _articles_mod.Article = xhs_direct["article"]
                xhs_orig = str(xhs_direct.get("orig_url") or xhs_art.url or raw_url).strip()
                pre_parts = [
                    p
                    for p in (
                        format_sender_header(
                            sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me
                        ).rstrip("\n"),
                        format_quote_blockquote(quote).rstrip("\n") if (quote and not quote_mapped) else "",
                        f"💬 {escape_html(convert_wechat_emojis(user_note.strip()))}" if user_note.strip() else "",
                    )
                    if p
                ]
                pre_prefix = ("\n".join(pre_parts) + "\n") if pre_parts else ""
                xhs_buttons = [[Button.url("🔗 原链接", xhs_orig)]] if xhs_orig else None

                try:
                    if xhs_direct["kind"] == "video":
                        vid_media: _xhs_mod.XhsMedia = xhs_direct["media"]
                        cov_raw: bytes | None = xhs_direct.get("cover")
                        v_cap = pre_prefix + format_xhs_caption(
                            account=xhs_art.account,
                            title=xhs_art.title,
                            has_explicit_title=xhs_art.has_explicit_title,
                            description=xhs_art.description,
                            orig_url=xhs_orig,
                            is_album=False,
                        )
                        vw, vh = xhs_art.video_size
                        vdur = 0.0
                        vthumb_bytes: bytes | None = None
                        vmeta = await _stickers_mod.run_in_media_executor(
                            lambda: _stickers_mod.extract_video_meta_and_thumb(
                                vid_media.data,
                                vid_media.filename,
                                path=vid_media.path,
                            )
                        )
                        if vmeta is not None:
                            vw, vh, vdur, vthumb_bytes = vmeta
                        if cov_raw:
                            cmeta = await _stickers_mod.run_in_media_executor(
                                lambda raw=cov_raw: _stickers_mod.prepare_video_cover_and_thumb(raw)
                            )
                            if cmeta is not None:
                                cw, ch, c_thumb, _c_cover = cmeta
                                if not vw or not vh:
                                    vw, vh = cw, ch
                                vthumb_bytes = c_thumb
                        v_file: Any
                        if vid_media.size > 10 * 1024 * 1024:
                            v_src: bytes | Path = Path(vid_media.path) if vid_media.path else vid_media.data
                            v_file = await upload_file_fast(
                                self.bot,
                                v_src,
                                file_name=vid_media.filename,
                                workers=self.config.transfer_parallel_connections,
                                part_size=self.config.transfer_part_size_bytes,
                            )
                        else:
                            v_file = vid_media.tg_file()
                        v_kw = dict(send_kw)
                        if xhs_buttons:
                            v_kw["buttons"] = xhs_buttons
                        if vthumb_bytes:
                            tb = io.BytesIO(vthumb_bytes)
                            tb.name = "thumb.jpg"
                            v_kw["thumb"] = tb
                        v_attrs = [
                            types.DocumentAttributeVideo(
                                duration=max(0, int(round(vdur))),
                                w=max(0, int(vw)),
                                h=max(0, int(vh)),
                                supports_streaming=True,
                            )
                        ]
                        try:
                            sent_v = await send_media_with_safe_caption(
                                self.bot,
                                tg_chat,
                                v_file,
                                caption=v_cap,
                                short_header=short_hdr,
                                supports_streaming=True,
                                attributes=v_attrs,
                                **v_kw,
                            )
                            self._record_tg_msg(
                                sent_v,
                                tg_chat=tg_chat,
                                thread_id=thread_id,
                                msg_uid=msg_uid,
                                svr_id=svr_id,
                                sender_name=sender_name,
                                snippet_text=xhs_art.title or "[小红书视频]",
                            )
                            return
                        except errors.RPCError as exc:
                            if is_topic_deleted_error(exc) or is_transient_error(exc):
                                raise
                            log.info("Telegram refused Xiaohongshu direct video (%s); falling back to link card", exc)

                    elif xhs_direct["kind"] == "images":
                        xhs_imgs: list[_xhs_mod.XhsMedia] = xhs_direct["images"]
                        is_album = len(xhs_imgs) >= 2
                        xhs_total_imgs = len(xhs_art.image_urls)
                        xhs_reader_url = ""
                        if xhs_total_imgs > len(xhs_imgs) and self.reader.enabled:
                            xhs_bot_uname = await self._get_bot_username()
                            xhs_reader_target = xhs_orig or xhs_art.url or raw_url
                            xhs_reader_url = (
                                self.reader.build_article_url(
                                    xhs_reader_target,
                                    bot_username=xhs_bot_uname,
                                    prefetch=False,
                                )
                                or ""
                            )
                        i_cap = pre_prefix + format_xhs_caption(
                            account=xhs_art.account,
                            title=xhs_art.title,
                            has_explicit_title=xhs_art.has_explicit_title,
                            description=xhs_art.description,
                            orig_url=xhs_orig,
                            reader_url=xhs_reader_url,
                            is_album=is_album,
                            sent_images=len(xhs_imgs),
                            total_images=xhs_total_imgs,
                        )
                        i_kw = dict(send_kw)
                        if not is_album and xhs_buttons:
                            i_kw["buttons"] = xhs_buttons
                        files_arg: Any = [im.tg_file() for im in xhs_imgs] if is_album else xhs_imgs[0].tg_file()
                        try:
                            sent_i = await send_media_with_safe_caption(
                                self.bot,
                                tg_chat,
                                files_arg,
                                caption=i_cap,
                                short_header=short_hdr,
                                force_document=False,
                                **i_kw,
                            )
                            primary_msg = sent_i[0] if isinstance(sent_i, list) and sent_i else sent_i
                            self._record_tg_msg(
                                primary_msg,
                                tg_chat=tg_chat,
                                thread_id=thread_id,
                                msg_uid=msg_uid,
                                svr_id=svr_id,
                                sender_name=sender_name,
                                snippet_text=xhs_art.title or "[小红书图文]",
                            )
                            return
                        except errors.RPCError as exc:
                            if is_topic_deleted_error(exc) or is_transient_error(exc):
                                raise
                            log.info("Telegram refused Xiaohongshu photo/album (%s); falling back to link card", exc)
                finally:
                    if xhs_direct.get("kind") == "video" and isinstance(xhs_direct.get("media"), _xhs_mod.XhsMedia):
                        xhs_direct["media"].close()
                    elif xhs_direct.get("kind") == "images":
                        for im_obj in xhs_direct.get("images") or ():
                            if isinstance(im_obj, _xhs_mod.XhsMedia):
                                im_obj.close()

        is_raw_wx_oa = "mp.weixin.qq.com" in (urlparse(raw_url or url).netloc or "").lower()
        cached = self.store.get_cached_article(url) if url else None
        if cached is None and raw_url and raw_url != url:
            cached = self.store.get_cached_article(raw_url)

        allow_social_fetch = bool(
            self.config.render_image_cards
            or self.config.enrich_links
            or self.reader.enabled
            or self.link_http_client is not None
        )
        is_social = bool(url and (is_xhs_note_url(url) or is_douyin_video_url(url) or is_bili_video_url(url)))
        if cached is None and is_social and allow_social_fetch:
            cached = await self.social.enrich_link(url)
        elif cached is None and self.config.enrich_links and url and not is_raw_wx_oa:
            cached = await enrich_link_metadata(url, self.store, self._get_http_client())

        effective_url = str((cached or {}).get("url") or url).strip()
        merged_title = self._pick_link_title(
            str(link.get("title") or ""),
            str((cached or {}).get("title") or ""),
        )
        merged_desc = str(link.get("description") or (cached or {}).get("description") or "").strip()
        source_name = str(
            link.get("source_name")
            or (cached or {}).get("account")
            or link.get("app_name")
            or ""
        ).strip()
        if self.is_official_account_thread(thread_id, data) and source_name in ("", "微信公众号"):
            oa_disp = self.contact_display_name(thread_id, fallback=sender_name).strip()
            if oa_disp and not oa_disp.startswith("gh_"):
                source_name = oa_disp
        effective_link: dict[str, Any] = {
            **link,
            "url": effective_url,
            "title": merged_title or effective_url or (source_name if is_mini_program else "") or ("微信小程序" if is_mini_program else "分享链接"),
            "description": merged_desc,
            "source_name": source_name,
        }
        src_info = identify_link_source(effective_link, app_type)
        rendered, btn_label, btn_url = format_link_card(
            effective_link,
            sender_name=sender_name,
            is_group=is_group,
            is_sender=is_sender,
            mentioned_me=mentioned_me,
            cached_article=cached,
        )
        if user_note.strip():
            rendered = f"{rendered}\n💬 {escape_html(convert_wechat_emojis(user_note.strip()))}"

        bot_uname = await self._get_bot_username() if self.reader.enabled else ""
        wrap_url = (
            (lambda u: self.reader.build_article_url(u, bot_username=bot_uname))
            if self.reader.enabled
            else None
        )
        oa_sec_html = format_oa_secondary_articles(oa_articles, wrap_url=wrap_url)
        extra_html = oa_sec_html
        if extra_html:
            rendered = f"{rendered}\n{extra_html}"

        is_xhs_note = bool(
            (raw_url and _xhs_mod.is_note_url(raw_url))
            or (effective_url and _xhs_mod.is_note_url(effective_url))
        )
        xhs_has_cached_content = False
        xhs_cover_fallbacks: tuple[str, ...] = ()
        if is_xhs_note:
            if cached and str(cached.get("content") or "").strip():
                xhs_has_cached_content = True
            for cand_url in (raw_url, url, effective_url):
                if not cand_url:
                    continue
                try:
                    cand_norm = _xhs_mod.normalize_url(cand_url)
                except ValueError:
                    continue
                cached_art_obj = self.reader.article_cache.get(cand_norm)
                if isinstance(cached_art_obj, _articles_mod.Article):
                    xhs_has_cached_content = True
                    if not xhs_cover_fallbacks and cached_art_obj.cover_fallbacks:
                        xhs_cover_fallbacks = cached_art_obj.cover_fallbacks
                    break

        lead_buttons: list[list[Any]] | None = None
        if effective_url:
            if self.reader.enabled:
                if is_xhs_note and not xhs_has_cached_content:
                    lead_buttons = [[Button.url("🔗 原链接", effective_url)]]
                else:
                    reader_target = raw_url if (is_raw_wx_oa and raw_url) else effective_url
                    reader_url = self.reader.build_article_url(reader_target, bot_username=bot_uname)
                    if reader_url:
                        lead_buttons = [
                            [
                                Button.url(src_info.button_label, reader_url),
                                Button.url("🔗 原链接", reader_target if is_raw_wx_oa else effective_url),
                            ]
                        ]
                    else:
                        lead_buttons = [[Button.url(src_info.button_label, effective_url)]]
            elif btn_label and btn_url:
                lead_buttons = [[Button.url(btn_label, btn_url)]]
        if lead_buttons:
            send_kw["buttons"] = lead_buttons

        cover_url = _first_http_url(
            link.get("thumb_url"),
            link.get("cover"),
            (cached or {}).get("cover"),
        )
        cover_235_url = _first_http_url(link.get("cover_235_url"))
        thumb_1_1_url = _first_http_url(link.get("thumb_1_1_url"))
        is_oa_push = bool(self.is_official_account_thread(thread_id, data) and not is_group and not is_sender)
        cover_client = self._get_http_client()
        short_hdr = format_sender_header(
            sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me
        ).rstrip("\n") or None

        sent = None
        cover_cache: dict[str, tuple[bytes, str] | None] = {}

        async def _get_cover(u: str) -> tuple[bytes, str] | None:
            clean_u = (u or "").strip()
            if not clean_u:
                return None
            if clean_u not in cover_cache:
                if _xhs_mod._https_media(clean_u):
                    if xhs_direct_images_failed:
                        cover_cache[clean_u] = None
                    else:
                        xhs_cov = await _xhs_mod.download_image(
                            clean_u,
                            fallbacks=xhs_cover_fallbacks if clean_u == cover_url else (),
                            client=self._get_xhs_http_client(),
                            use_host_health=(self.link_http_client is None),
                        )
                        cover_cache[clean_u] = (xhs_cov.data, xhs_cov.filename) if xhs_cov is not None else None
                else:
                    cover_cache[clean_u] = await fetch_link_cover_photo(clean_u, http_client=cover_client)
            return cover_cache[clean_u]

        # 1. Official WeChat multi-article OA card (`2..N` items) when `render_image_cards=True`
        if self.config.render_image_cards and len(oa_articles) >= 2:
            shown_articles = oa_articles[:OA_CARD_MAX_ARTICLES]
            desired_urls: list[str] = []
            for idx, item in enumerate(shown_articles):
                if idx == 0:
                    u_cand = str(item.get("cover_235_1") or item.get("cover") or cover_url or "").strip()
                else:
                    u_cand = str(item.get("cover_1_1") or item.get("cover") or "").strip()
                desired_urls.append(u_cand)

            unique_urls = [u for u in dict.fromkeys(desired_urls) if u]
            if unique_urls:
                fetched_list = await asyncio.gather(
                    *(fetch_link_cover_photo(u, http_client=cover_client) for u in unique_urls)
                )
                for u_key, res_val in zip(unique_urls, fetched_list, strict=False):
                    cover_cache[u_key] = res_val

            card_articles: list[dict[str, Any]] = []
            for idx, (item, u_cand) in enumerate(zip(shown_articles, desired_urls, strict=False)):
                raw_t = (
                    effective_link["title"]
                    if idx == 0 and effective_link.get("title")
                    else str(item.get("title") or item.get("digest") or "")
                )
                hit = cover_cache.get(u_cand) if u_cand else None
                card_articles.append(
                    {
                        "title": convert_wechat_emojis(raw_t),
                        "cover_bytes": hit[0] if hit is not None else None,
                    }
                )

            oa_card_png = await asyncio.to_thread(
                render_oa_multi_card,
                articles=card_articles,
                source_name=convert_wechat_emojis(source_name) if source_name else None,
            )
            if oa_card_png is not None:
                multi_buttons: list[list[Any]] = list(lead_buttons) if lead_buttons else []
                for pos, item in enumerate(shown_articles[1:], start=2):
                    item_url = str(item.get("url") or "").strip()
                    if not item_url.startswith(("http://", "https://")):
                        continue
                    item_href = (wrap_url(item_url) if callable(wrap_url) else None) or item_url
                    raw_btn_title = convert_wechat_emojis(
                        str(item.get("title") or item.get("digest") or "阅读文章").strip()
                    )
                    btn_text = f"{pos}. {_truncate_oa_button_title(raw_btn_title)}"
                    multi_buttons.append([Button.url(btn_text, item_href)])

                multi_kw = dict(send_kw)
                if multi_buttons:
                    multi_kw["buttons"] = multi_buttons
                card_caption = self._build_card_caption(
                    sender_name=sender_name,
                    is_group=is_group,
                    is_sender=is_sender,
                    mentioned_me=mentioned_me,
                    quote=quote,
                    quote_mapped=quote_mapped,
                    extra_text=user_note,
                )
                buf = io.BytesIO(oa_card_png)
                buf.name = "oa_card.png"
                sent = await send_media_with_safe_caption(
                    self.bot,
                    tg_chat,
                    buf,
                    caption=card_caption,
                    short_header=short_hdr,
                    **multi_kw,
                )

        # 1b. WeChat Mini Program card (pure visual card: no AppID/原始ID/路径 footer and no external buttons)
        if sent is None and is_mini_program and self.config.render_image_cards:
            mp_icon_url = _first_http_url((mini_program_info or {}).get("icon_url"))
            mp_cover_url = next(
                (u for u in (cover_url, thumb_1_1_url, cover_235_url) if u and u != mp_icon_url),
                "",
            )
            icon_hit = await _get_cover(mp_icon_url) if mp_icon_url else None
            cover_hit = await _get_cover(mp_cover_url) if mp_cover_url else None
            mp_card_png = await asyncio.to_thread(
                render_mini_program_card,
                title=convert_wechat_emojis(effective_link["title"]),
                description=convert_wechat_emojis(merged_desc),
                app_name=convert_wechat_emojis(source_name) if source_name else None,
                icon_bytes=icon_hit[0] if icon_hit is not None else None,
                cover_bytes=cover_hit[0] if cover_hit is not None else None,
            )
            if mp_card_png is not None:
                if is_sender and self._can_send_as_user(need_file=True):
                    user_reply_to, user_quote_mapped = self._resolve_user_reply_target(
                        thread_id=thread_id,
                        tg_chat=tg_chat,
                        tg_topic=tg_topic,
                        quote=quote,
                        bot_reply_to=send_kw.get("reply_to"),
                        bot_quote_mapped=quote_mapped,
                    )
                    silent = bool(send_kw.get("silent", False))
                    u_cap = self._build_card_caption(
                        sender_name="",
                        is_group=False,
                        is_sender=False,
                        mentioned_me=False,
                        quote=quote,
                        quote_mapped=user_quote_mapped,
                        extra_text=user_note,
                    )
                    u_buf = io.BytesIO(mp_card_png)
                    u_buf.name = "mini_program_card.png"
                    try:
                        sent_u = await self._send_user_media_with_safe_caption(
                            tg_chat,
                            u_buf,
                            caption=u_cap,
                            reply_to=user_reply_to,
                            silent=silent,
                        )
                    except Exception as exc:
                        if is_topic_deleted_error(exc) or is_transient_error(exc):
                            raise
                        log.debug("Could not send mini program card via user client (%s); falling back to bot", exc)
                        sent_u = None
                    if sent_u is not None:
                        self._record_user_card_msg(
                            sent_u,
                            tg_chat=tg_chat,
                            thread_id=thread_id,
                            msg_uid=msg_uid,
                            svr_id=svr_id,
                            sender_name="我",
                            snippet_text=str(effective_link.get("title") or source_name or "[小程序]"),
                        )
                        return
                card_caption = self._build_card_caption(
                    sender_name=sender_name,
                    is_group=is_group,
                    is_sender=is_sender,
                    mentioned_me=mentioned_me,
                    quote=quote,
                    quote_mapped=quote_mapped,
                    extra_text=user_note,
                )
                buf = io.BytesIO(mp_card_png)
                buf.name = "mini_program_card.png"
                sent = await send_media_with_safe_caption(
                    self.bot,
                    tg_chat,
                    buf,
                    caption=card_caption,
                    short_header=short_hdr,
                    **send_kw,
                )

        # 2a. Direct Official Account single-article push (`gh_*`) -> official 2.35:1 large cover photo
        #     + Telegram message caption (bold title + plain description text) + buttons below
        if sent is None and not is_mini_program and is_oa_push and len(oa_articles) < 2:
            oa_push_body = format_oa_single_push_caption(effective_link["title"], merged_desc)
            lead_item = oa_articles[0] if oa_articles else {}
            banner_hit: tuple[bytes, str] | None = None
            if self.config.oa_cover_photo or self.config.render_image_cards:
                for banner_cand in (
                    cover_235_url,
                    str(lead_item.get("cover_235_1") or lead_item.get("cover") or "").strip(),
                    cover_url,
                    thumb_1_1_url,
                ):
                    if banner_cand:
                        banner_hit = await _get_cover(banner_cand)
                        if banner_hit is not None:
                            break
            if banner_hit is not None:
                cover_bytes, cover_name = banner_hit
                buf = io.BytesIO(cover_bytes)
                buf.name = cover_name
                sent = await send_media_with_safe_caption(
                    self.bot,
                    tg_chat,
                    buf,
                    caption=oa_push_body,
                    short_header=short_hdr,
                    **send_kw,
                )
            else:
                sent = await send_html_chunked(
                    self.bot,
                    tg_chat,
                    oa_push_body,
                    link_preview=False,
                    **send_kw,
                )

        # 2b. Forwarded/shared horizontal link card (`link_card.png` in DM/group chats, matching wtb)
        if sent is None and not is_mini_program and self.config.render_image_cards and not is_oa_push and len(oa_articles) < 2:
            thumb_hit = await _get_cover(thumb_1_1_url) if thumb_1_1_url else None
            if thumb_hit is None and cover_url:
                thumb_hit = await _get_cover(cover_url)
            if thumb_hit is None and cover_235_url:
                thumb_hit = await _get_cover(cover_235_url)
            thumb_bytes = thumb_hit[0] if thumb_hit is not None else None
            card_png = await asyncio.to_thread(
                render_link_card,
                title=convert_wechat_emojis(effective_link["title"]),
                description=convert_wechat_emojis(merged_desc),
                url=effective_url,
                source_name=convert_wechat_emojis(source_name) if source_name else None,
                app_type=app_type,
                thumbnail_bytes=thumb_bytes,
            )
            if card_png is not None:
                if is_sender and self._can_send_as_user(need_file=True):
                    user_reply_to, user_quote_mapped = self._resolve_user_reply_target(
                        thread_id=thread_id,
                        tg_chat=tg_chat,
                        tg_topic=tg_topic,
                        quote=quote,
                        bot_reply_to=send_kw.get("reply_to"),
                        bot_quote_mapped=quote_mapped,
                    )
                    silent = bool(send_kw.get("silent", False))
                    u_base_cap = (
                        self._build_card_caption(
                            sender_name="",
                            is_group=False,
                            is_sender=False,
                            mentioned_me=False,
                            quote=quote,
                            quote_mapped=user_quote_mapped,
                            extra_text=user_note,
                        )
                        or ""
                    )
                    inline_ok = False
                    sent_u: Any | None = None
                    if lead_buttons:
                        inline_ok, sent_u = await self._send_user_inline_card(
                            tg_chat,
                            card_png=card_png,
                            caption_html=u_base_cap,
                            buttons=lead_buttons,
                            title=str(effective_link.get("title") or "分享链接"),
                            reply_to=user_reply_to,
                            silent=silent,
                            file_name="link_card.png",
                        )
                    if not inline_ok:
                        link_anchor = (
                            f'<a href="{escape_html(effective_url)}"><b>{escape_html(src_info.button_label)}</b></a>'
                            if effective_url
                            else ""
                        )
                        u_cap = "\n".join(p for p in (u_base_cap, link_anchor) if p).strip() or None
                        u_buf = io.BytesIO(card_png)
                        u_buf.name = "link_card.png"
                        try:
                            sent_u = await self._send_user_media_with_safe_caption(
                                tg_chat,
                                u_buf,
                                caption=u_cap,
                                reply_to=user_reply_to,
                                silent=silent,
                            )
                        except Exception as exc:
                            if is_topic_deleted_error(exc) or is_transient_error(exc):
                                raise
                            log.debug("Could not send mobile link card via user client (%s); falling back to bot", exc)
                            sent_u = None
                    if inline_ok or sent_u is not None:
                        self._record_user_card_msg(
                            sent_u,
                            tg_chat=tg_chat,
                            thread_id=thread_id,
                            msg_uid=msg_uid,
                            svr_id=svr_id,
                            sender_name="我",
                            snippet_text=str(effective_link.get("title") or effective_url),
                        )
                        return
                card_caption = self._build_card_caption(
                    sender_name=sender_name,
                    is_group=is_group,
                    is_sender=is_sender,
                    mentioned_me=mentioned_me,
                    quote=quote,
                    quote_mapped=quote_mapped,
                    extra_text=user_note,
                )
                buf = io.BytesIO(card_png)
                buf.name = "link_card.png"
                sent = await send_media_with_safe_caption(
                    self.bot,
                    tg_chat,
                    buf,
                    caption=card_caption,
                    short_header=short_hdr,
                    **send_kw,
                )

        # 3. Non-card cover photo mode (when `render_image_cards=False` or CJK font fallback returned `None`)
        if sent is None and not is_mini_program and self.config.oa_cover_photo and (cover_235_url or cover_url):
            cover_hit = await _get_cover(cover_235_url or cover_url)
            if cover_hit is None and cover_235_url and cover_url and cover_url != cover_235_url:
                cover_hit = await _get_cover(cover_url)
            if cover_hit is not None:
                cover_bytes, cover_name = cover_hit
                buf = io.BytesIO(cover_bytes)
                buf.name = cover_name
                sent = await send_media_with_safe_caption(
                    self.bot,
                    tg_chat,
                    buf,
                    caption=rendered,
                    short_header=short_hdr,
                    **send_kw,
                )

        if sent is None:
            if is_sender and not is_oa_push and len(oa_articles) < 2 and self._can_send_as_user(need_file=False):
                user_reply_to, user_quote_mapped = self._resolve_user_reply_target(
                    thread_id=thread_id,
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    quote=quote,
                    bot_reply_to=send_kw.get("reply_to"),
                    bot_quote_mapped=quote_mapped,
                )
                u_rendered, _, _ = format_link_card(
                    effective_link,
                    sender_name="",
                    is_group=False,
                    is_sender=False,
                    mentioned_me=False,
                    cached_article=cached,
                )
                if quote and not user_quote_mapped:
                    u_rendered = f"{format_quote_blockquote(quote)}{u_rendered}"
                if user_note.strip():
                    u_rendered = f"{u_rendered}\n💬 {escape_html(convert_wechat_emojis(user_note.strip()))}"
                if extra_html:
                    u_rendered = f"{u_rendered}\n{extra_html}"
                silent = bool(send_kw.get("silent", False))
                inline_ok = False
                sent_u = None
                if lead_buttons:
                    inline_ok, sent_u = await self._send_user_inline_card(
                        tg_chat,
                        card_png=None,
                        caption_html=u_rendered,
                        buttons=lead_buttons,
                        title=str(effective_link.get("title") or "分享链接"),
                        reply_to=user_reply_to,
                        silent=silent,
                    )
                if not inline_ok:
                    try:
                        sent_u = await self._send_user_html_chunked(
                            tg_chat,
                            u_rendered,
                            reply_to=user_reply_to,
                            silent=silent,
                        )
                    except Exception as exc:
                        if is_topic_deleted_error(exc) or is_transient_error(exc):
                            raise
                        log.debug("Could not send mobile link text via user client (%s); falling back to bot", exc)
                        sent_u = None
                if inline_ok or sent_u is not None:
                    self._record_user_card_msg(
                        sent_u,
                        tg_chat=tg_chat,
                        thread_id=thread_id,
                        msg_uid=msg_uid,
                        svr_id=svr_id,
                        sender_name="我",
                        snippet_text=str(effective_link.get("title") or effective_url),
                    )
                    return
            sent = await send_html_chunked(self.bot, tg_chat, rendered, **send_kw)
        self._record_tg_msg(
            sent,
            tg_chat=tg_chat,
            thread_id=thread_id,
            msg_uid=msg_uid,
            svr_id=svr_id,
            sender_name=sender_name,
            snippet_text=str(effective_link.get("title") or effective_url),
        )

    async def _deliver_single_message(
        self,
        *,
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        tg_topic: int,
        reply_to: int | None,
        quote_mapped: bool,
    ) -> None:
        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        mentioned_me = self._is_mentioned_me(data)
        sender_name = str(data.get("sender_name") or "")
        msg_type = str(data.get("msg_type") or "unknown").lower()
        text = str(data.get("text") or "")
        quote = data.get("quote") if isinstance(data.get("quote"), dict) else None
        media = data.get("media") if isinstance(data.get("media"), dict) else None

        send_kw: dict[str, Any] = {"parse_mode": "html"}
        if reply_to:
            send_kw["reply_to"] = reply_to
        is_muted_thread = self.config.sync_wechat_mute and self._is_thread_muted(thread_id, data)
        if (is_sender or is_muted_thread) and not mentioned_me:
            send_kw["silent"] = True

        ctx = InboundMessageContext(
            data=data,
            thread_id=thread_id,
            tg_chat=tg_chat,
            tg_topic=tg_topic,
            reply_to=reply_to,
            quote_mapped=quote_mapped,
            msg_uid=msg_uid,
            svr_id=svr_id,
            is_sender=is_sender,
            is_group=is_group,
            mentioned_me=mentioned_me,
            sender_name=sender_name,
            msg_type=msg_type,
            text=text,
            quote=quote,
            media=media,
            send_kw=send_kw,
        )
        handler = MESSAGE_HANDLERS.get(msg_type, _handle_unknown)
        await handler(self, ctx)  # type: ignore[arg-type]

    async def _deliver_media_item(
        self,
        *,
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        tg_topic: int = 0,
        send_kw: dict[str, Any],
        fallback_label: str,
        force_document: bool = False,
        quote_mapped: bool = False,
        mentioned_me: bool = False,
        allow_auto_fetch: bool = True,
    ) -> None:
        import tg_bridge.core as _core_mod

        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        sender_name = str(data.get("sender_name") or "")
        media = data.get("media") if isinstance(data.get("media"), dict) else {}
        quote = data.get("quote") if isinstance(data.get("quote"), dict) else None

        caption_parts: list[str] = []
        hdr = format_sender_header(
            sender_name,
            is_group=is_group,
            is_sender=is_sender,
            mentioned_me=mentioned_me,
        ).rstrip("\n")
        if hdr:
            caption_parts.append(hdr)
        if quote and not quote_mapped:
            caption_parts.append(format_quote_blockquote(quote).rstrip("\n"))
        if data.get("text"):
            caption_parts.append(escape_html(str(data["text"])))

        available = bool(media.get("available", True))
        has_thumb = bool(media.get("has_thumb", False))
        declared_size = int(media.get("declared_size") or media.get("size") or 0)
        orig_fname = str(media.get("filename") or f"{msg_uid or 'media'}.bin")
        fname = orig_fname
        msg_type = str(data.get("msg_type") or "file").lower()
        if msg_type == "file":
            force_document = True
        base_caption = "\n".join(p for p in caption_parts if p)

        raw: bytes | None = None
        dl_mime = ""
        streamed_path: Path | None = None
        tmp_dir: str | None = None
        used_thumb_fallback = False
        decrypt_error_msg = ""
        has_original_flag = "is_original" in media
        is_original_confirmed = bool(media.get("is_original", True)) if available else False

        try:
            auto_fetch_attempted = False
            auto_fetch_succeeded = False
            fetched_sz = 0
            need_auto_fetch = (not available) or (
                msg_type == "image" and has_original_flag and not is_original_confirmed
            )
            # Automatically trigger WeChat native download for incoming original images and size-capped videos/files
            if (
                allow_auto_fetch
                and need_auto_fetch
                and msg_uid
                and callable(getattr(self.wechat, "fetch_media", None))
                and self._should_auto_fetch_media(
                    msg_type,
                    thread_id,
                    is_sender=is_sender,
                    declared_size=declared_size,
                    tg_chat=tg_chat,
                    data=data,
                    mentioned_me=mentioned_me,
                )
            ):
                auto_fetch_attempted = True
                fetch_timeout = 60.0 if msg_type in ("video", "file") else 45.0
                try:
                    auto_fetch_res = await self.wechat.fetch_media(
                        msg_uid,
                        thread_id=thread_id,
                        svr_id=svr_id,
                        timeout=fetch_timeout,
                    )
                    if isinstance(auto_fetch_res, dict) and auto_fetch_res.get("ok", True):
                        auto_fetch_succeeded = True
                        msg_uid = str(auto_fetch_res.get("msg_uid") or msg_uid)
                        available = True
                        has_original_flag = True
                        is_original_confirmed = bool(auto_fetch_res.get("is_original", True))
                        declared_size = int(auto_fetch_res.get("declared_size") or declared_size)
                        fetched_sz = int(auto_fetch_res.get("size") or 0)
                        if fetched_sz > declared_size and declared_size <= 0:
                            declared_size = fetched_sz
                        if auto_fetch_res.get("filename"):
                            orig_fname = str(auto_fetch_res["filename"])
                            fname = orig_fname
                except WeChatdError as exc:
                    if exc.status_code >= 500:
                        decrypt_error_msg = exc.message
                except Exception as exc:
                    log.debug("Auto-fetch media (%s) skipped for %s: %s", msg_type, msg_uid, exc)

            # Even if initial SSE reported `available=False` and UI auto-fetch failed (e.g. 422),
            # WeChat may have landed the file asynchronously in the meantime—probe `tier="full"` first!
            if msg_uid and (available or auto_fetch_attempted):
                if not available and not auto_fetch_succeeded and msg_type == "image":
                    has_original_flag = True
                    is_original_confirmed = False
                stream_hint_size = max(declared_size, fetched_sz)
                if (
                    stream_hint_size > STREAM_MEDIA_THRESHOLD_BYTES
                    and callable(getattr(self.wechat, "download_media_to_file", None))
                ):
                    tmp_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix="wxbridge_in_")
                    safe_base = Path(fname).name or "media.bin"
                    dest = Path(tmp_dir) / safe_base
                    try:
                        streamed_path, dl_mime = await self.wechat.download_media_to_file(msg_uid, dest, tier="full")
                    except WeChatdError as exc:
                        streamed_path = None
                        if exc.status_code >= 500:
                            decrypt_error_msg = exc.message
                            log.warning(
                                "WeChat media full stream failed for %s (HTTP %s): %s",
                                msg_uid,
                                exc.status_code,
                                exc.message,
                            )
                else:
                    try:
                        raw, dl_mime = await self.wechat.download_media(msg_uid, tier="full")
                    except WeChatdError as exc:
                        raw = None
                        if exc.status_code >= 500:
                            decrypt_error_msg = exc.message
                            log.warning(
                                "WeChat media full download failed for %s (HTTP %s): %s",
                                msg_uid,
                                exc.status_code,
                                exc.message,
                            )

            if msg_type == "image" and not used_thumb_fallback:
                if raw is not None:
                    raw, dl_mime, fname = await asyncio.to_thread(
                        normalize_image_bytes_and_filename,
                        raw,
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

            if msg_type == "image" and not used_thumb_fallback and (raw is not None or streamed_path is not None):
                force_document = await asyncio.to_thread(
                    should_send_image_as_document,
                    streamed_path or raw,
                )

            if raw is None and streamed_path is None and msg_uid and has_thumb:
                try:
                    raw, dl_mime = await self.wechat.download_media(msg_uid, tier="thumb")
                    if msg_type == "image" and raw is not None:
                        raw, dl_mime, _ = await asyncio.to_thread(
                            normalize_image_bytes_and_filename,
                            raw,
                            dl_mime,
                            "thumb.jpg",
                            ffmpeg_bin=self.ffmpeg_bin,
                        )
                    size_hint = f" ({declared_size / (1024 * 1024):.1f} MiB)" if declared_size > 0 else ""
                    caption_parts.append(f"⚠️ 原文件未落盘，已发送缩略图{size_hint}")
                    fname = "thumb.jpg"
                    force_document = False
                    used_thumb_fallback = True
                except WeChatdError as exc:
                    raw = None
                    if exc.status_code >= 500:
                        decrypt_error_msg = decrypt_error_msg or exc.message
                        log.warning(
                            "WeChat media thumb download failed for %s (HTTP %s): %s",
                            msg_uid,
                            exc.status_code,
                            exc.message,
                        )

            need_retry_btn = bool(
                msg_uid
                and (
                    (raw is None and streamed_path is None)
                    or used_thumb_fallback
                    or (msg_type == "image" and has_original_flag and not is_original_confirmed)
                )
            )
            if (
                msg_type == "image"
                and (raw is not None or streamed_path is not None)
                and not used_thumb_fallback
                and has_original_flag
                and not is_original_confirmed
            ):
                dims = await asyncio.to_thread(probe_image_dimensions, streamed_path or raw)
                actual_sz = streamed_path.stat().st_size if streamed_path is not None else len(raw or b"")
                detail_parts: list[str] = []
                if dims is not None:
                    detail_parts.append(f"{dims[0]}×{dims[1]}")
                if actual_sz > 0:
                    detail_parts.append(format_human_bytes(actual_sz))
                detail_s = f"（{' · '.join(detail_parts)}）" if detail_parts else ""
                caption_parts.append(f"⚠️ 已回传当前可用版本{detail_s}")

            fetch_buttons = (
                [[Button.inline("📥 让微信下载并回传", f"{_core_mod.MEDIA_FETCH_CALLBACK_PREFIX}run")]]
                if need_retry_btn
                else None
            )

            caption = "\n".join(p for p in caption_parts if p)
            if raw is None and streamed_path is None:
                if declared_size >= 1024 * 1024:
                    size_hint = f" ({declared_size / (1024 * 1024):.1f} MiB)"
                elif declared_size > 0:
                    size_hint = f" ({declared_size} B)"
                else:
                    size_hint = ""
                if decrypt_error_msg:
                    reason_tag = f"（解密失败：{escape_html(decrypt_error_msg[:80])}）"
                else:
                    reason_tag = "（未下载）"
                if is_sender and fetch_buttons is None and self._can_send_as_user(need_file=False):
                    user_reply_to, user_quote_mapped = self._resolve_user_reply_target(
                        thread_id=thread_id,
                        tg_chat=tg_chat,
                        tg_topic=tg_topic,
                        quote=quote,
                        bot_reply_to=send_kw.get("reply_to"),
                        bot_quote_mapped=quote_mapped,
                    )
                    u_parts: list[str] = []
                    if quote and not user_quote_mapped:
                        u_parts.append(format_quote_blockquote(quote).rstrip("\n"))
                    if data.get("text"):
                        u_parts.append(escape_html(str(data["text"])))
                    u_cap_prefix = "\n".join(p for p in u_parts if p)
                    u_notice = f"{u_cap_prefix}\n{fallback_label} {escape_html(orig_fname)}{size_hint}{reason_tag}".strip()
                    try:
                        sent_u = await self._send_user_html_chunked(
                            tg_chat,
                            u_notice,
                            reply_to=user_reply_to,
                            silent=bool(send_kw.get("silent", False)),
                        )
                        self._record_user_card_msg(
                            sent_u,
                            tg_chat=tg_chat,
                            thread_id=thread_id,
                            msg_uid=msg_uid,
                            svr_id=svr_id,
                            sender_name="我",
                            snippet_text=fallback_label,
                        )
                        return
                    except Exception as exc:
                        if is_topic_deleted_error(exc) or is_transient_error(exc):
                            raise
                        log.debug("Could not send mobile unlanded media notice via user (%s); falling back to bot", exc)
                notice = f"{caption}\n{fallback_label} {escape_html(orig_fname)}{size_hint}{reason_tag}".strip()
                fb_kw = dict(send_kw)
                if fetch_buttons is not None:
                    fb_kw["buttons"] = fetch_buttons
                sent = await send_html_chunked(self.bot, tg_chat, notice, **fb_kw)
                self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)
                sent_id = getattr(sent, "id", None)
                if sent_id is not None and fetch_buttons is not None:
                    self._remember_unlanded_media(
                        tg_chat,
                        int(sent_id),
                        msg_type=msg_type,
                        filename=orig_fname,
                        base_text=notice,
                        has_media=False,
                        delivered_size=0,
                    )
                return

            async def _prepare_file_arg(client: Any) -> Any:
                if streamed_path is not None:
                    return await upload_file_fast(
                        client,
                        streamed_path,
                        file_name=fname,
                        workers=self.config.transfer_parallel_connections,
                        part_size=self.config.transfer_part_size_bytes,
                    )
                assert raw is not None
                if len(raw) > 10 * 1024 * 1024:
                    return await upload_file_fast(
                        client,
                        raw,
                        file_name=fname,
                        workers=self.config.transfer_parallel_connections,
                        part_size=self.config.transfer_part_size_bytes,
                    )
                buf_obj = io.BytesIO(raw)
                buf_obj.name = fname
                return buf_obj

            if is_sender and fetch_buttons is None and self._can_send_as_user(need_file=True):
                user_reply_to, user_quote_mapped = self._resolve_user_reply_target(
                    thread_id=thread_id,
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    quote=quote,
                    bot_reply_to=send_kw.get("reply_to"),
                    bot_quote_mapped=quote_mapped,
                )
                u_cap_parts: list[str] = []
                if quote and not user_quote_mapped:
                    u_cap_parts.append(format_quote_blockquote(quote).rstrip("\n"))
                if data.get("text"):
                    u_cap_parts.append(escape_html(str(data["text"])))
                u_caption = "\n".join(p for p in u_cap_parts if p) or None
                try:
                    u_file_arg = await _prepare_file_arg(self.user)
                    sent_u = await self._send_user_media_with_safe_caption(
                        tg_chat,
                        u_file_arg,
                        caption=u_caption,
                        force_document=force_document,
                        reply_to=user_reply_to,
                        silent=bool(send_kw.get("silent", False)),
                    )
                    self._record_user_card_msg(
                        sent_u,
                        tg_chat=tg_chat,
                        thread_id=thread_id,
                        msg_uid=msg_uid,
                        svr_id=svr_id,
                        sender_name="我",
                        snippet_text=fallback_label,
                    )
                    return
                except Exception as exc:
                    if is_topic_deleted_error(exc) or is_transient_error(exc):
                        raise
                    log.debug("Could not send mobile media via user client (%s); falling back to bot", exc)

            file_arg = await _prepare_file_arg(self.bot)

            file_kw = dict(send_kw)
            if msg_type == "video" and not used_thumb_fallback and not force_document:
                file_kw.setdefault("supports_streaming", True)
            if fetch_buttons is not None:
                file_kw["buttons"] = fetch_buttons
            sent = await send_media_with_safe_caption(
                self.bot,
                tg_chat,
                file_arg,
                caption=caption or None,
                short_header=hdr or None,
                force_document=force_document,
                **file_kw,
            )
            self._record_tg_msg(
                sent,
                tg_chat=tg_chat,
                thread_id=thread_id,
                msg_uid=msg_uid,
                svr_id=svr_id,
                sender_name=sender_name,
                snippet_text=fallback_label,
            )
            sent_id = getattr(sent, "id", None)
            if sent_id is not None and fetch_buttons is not None:
                delivered_sz = streamed_path.stat().st_size if streamed_path is not None else len(raw or b"")
                self._remember_unlanded_media(
                    tg_chat,
                    int(sent_id),
                    msg_type=msg_type,
                    filename=orig_fname,
                    base_text=base_caption,
                    has_media=True,
                    delivered_size=delivered_sz,
                )
        finally:
            if tmp_dir is not None:
                await asyncio.to_thread(shutil.rmtree, tmp_dir, True)

    async def _deliver_voice(
        self,
        *,
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        tg_topic: int = 0,
        send_kw: dict[str, Any],
        mentioned_me: bool = False,
    ) -> None:
        import tg_bridge.core as _core_mod

        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        sender_name = str(data.get("sender_name") or "")
        media = data.get("media") if isinstance(data.get("media"), dict) else {}

        header_html = format_sender_header(
            sender_name,
            is_group=is_group,
            is_sender=is_sender,
            mentioned_me=mentioned_me,
        ).rstrip("\n")

        raw: bytes | None = None
        if msg_uid:
            with contextlib.suppress(WeChatdError):
                raw, _ = await self.wechat.download_media(msg_uid, tier="full")

        stt_configured = self._is_voice_stt_configured()
        auto_stt = bool(raw) and self._should_auto_transcribe_voice(
            thread_id=thread_id,
            data=data,
            is_group=is_group,
            is_sender=is_sender,
        )
        if auto_stt:
            voice_buttons: list[list[Any]] | None = [
                [Button.inline("⏳ 转写中…", f"{_core_mod.VOICE_STT_CALLBACK_PREFIX}busy")]
            ]
        elif stt_configured and self.config.voice_stt_button:
            voice_buttons = [[Button.inline("📝 转文字", f"{_core_mod.VOICE_STT_CALLBACK_PREFIX}run")]]
        else:
            voice_buttons = None

        caption: str | None = header_html or None
        voice_send_kw = dict(send_kw)
        if voice_buttons is not None:
            voice_send_kw["buttons"] = voice_buttons

        if is_sender:
            user_reply_to, _ = self._resolve_user_reply_target(
                thread_id=thread_id,
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                quote=None,
                bot_reply_to=send_kw.get("reply_to"),
                bot_quote_mapped=False,
            )
            silent = bool(send_kw.get("silent", False))

            if not raw and self._can_send_as_user(need_file=False):
                dur = media.get("duration_sec") or 0
                u_line = f"🎙️ [语音 {dur}s]（音频未落盘）"
                try:
                    sent_u = await self._send_user_html_chunked(
                        tg_chat,
                        u_line,
                        reply_to=user_reply_to,
                        silent=silent,
                    )
                    self._record_user_card_msg(
                        sent_u,
                        tg_chat=tg_chat,
                        thread_id=thread_id,
                        msg_uid=msg_uid,
                        svr_id=svr_id,
                        sender_name="我",
                        snippet_text="[语音]",
                    )
                    return
                except Exception as exc:
                    if is_topic_deleted_error(exc) or is_transient_error(exc):
                        raise
                    log.debug("Could not send mobile unlanded voice via user (%s); falling back to bot", exc)

        if not raw:
            dur = media.get("duration_sec") or 0
            base_line = f"{header_html + chr(10) if header_html else ''}🎙️ [语音 {dur}s]（音频未落盘）"
            sent = await send_html_chunked(self.bot, tg_chat, base_line, **voice_send_kw)
            self._record_tg_msg(
                sent,
                tg_chat=tg_chat,
                thread_id=thread_id,
                msg_uid=msg_uid,
                svr_id=svr_id,
                sender_name=sender_name,
                snippet_text="[语音]",
            )
            sent_id = getattr(sent, "id", None)
            if sent_id is not None and voice_buttons is not None:
                self._remember_voice_header(tg_chat, int(sent_id), base_line)
            return

        ogg_bytes: bytes | None = None
        duration = 0.0
        try:
            ogg_bytes, duration = await _core_mod.silk_to_opus(
                raw,
                pilk_module=self.pilk_module,
                ffmpeg_bin=self.ffmpeg_bin,
            )
        except MediaConversionError as exc:
            log.warning("SILK->Opus conversion failed (%s); falling back to raw attachment", exc)

        if is_sender and self._can_send_as_user(need_file=True):
            try:
                if ogg_bytes is not None:
                    u_buf = io.BytesIO(ogg_bytes)
                    u_buf.name = "voice.ogg"
                    u_vkw: dict[str, Any] = {
                        "parse_mode": "html",
                        "silent": silent,
                        "voice_note": True,
                        "attributes": [types.DocumentAttributeAudio(duration=int(round(duration or 1)), voice=True)],
                    }
                    if user_reply_to is not None:
                        u_vkw["reply_to"] = user_reply_to
                    sent_u = await self._send_as_user_guarded(
                        tg_chat,
                        lambda: self.user.send_file(tg_chat, u_buf, caption=None, **u_vkw),
                        has_media=True,
                        html_text="",
                    )
                else:
                    u_buf = io.BytesIO(raw)
                    u_buf.name = str(media.get("filename") or "voice.silk")
                    sent_u = await self._send_user_media_with_safe_caption(
                        tg_chat,
                        u_buf,
                        caption="🎙️ [语音原始文件]",
                        force_document=True,
                        reply_to=user_reply_to,
                        silent=silent,
                    )
                self._record_user_card_msg(
                    sent_u,
                    tg_chat=tg_chat,
                    thread_id=thread_id,
                    msg_uid=msg_uid,
                    svr_id=svr_id,
                    sender_name="我",
                    snippet_text="[语音]",
                )
                return
            except Exception as exc:
                if is_topic_deleted_error(exc) or is_transient_error(exc):
                    raise
                log.debug("Could not send mobile voice via user client (%s); falling back to bot", exc)

        if ogg_bytes is not None:
            buf = io.BytesIO(ogg_bytes)
            buf.name = "voice.ogg"
            sent = await self.bot.send_file(
                tg_chat,
                buf,
                caption=caption,
                voice_note=True,
                attributes=[types.DocumentAttributeAudio(duration=int(round(duration or 1)), voice=True)],
                **voice_send_kw,
            )
            remembered_hdr = header_html
        else:
            buf = io.BytesIO(raw)
            buf.name = str(media.get("filename") or "voice.silk")
            fb_hdr = f"{header_html + chr(10) if header_html else ''}🎙️ [语音原始文件]"
            sent = await send_media_with_safe_caption(
                self.bot,
                tg_chat,
                buf,
                caption=fb_hdr,
                short_header=fb_hdr,
                force_document=True,
                **voice_send_kw,
            )
            remembered_hdr = fb_hdr

        self._record_tg_msg(
            sent,
            tg_chat=tg_chat,
            thread_id=thread_id,
            msg_uid=msg_uid,
            svr_id=svr_id,
            sender_name=sender_name,
            snippet_text="[语音]",
        )
        sent_id = getattr(sent, "id", None)
        if sent_id is not None:
            if voice_buttons is not None:
                self._remember_voice_header(tg_chat, int(sent_id), remembered_hdr)
            if auto_stt:
                self._stt_inflight.add((int(tg_chat), int(sent_id)))
                self._spawn_bg_task(
                    self._auto_transcribe_voice(
                        tg_chat=int(tg_chat),
                        tg_msg_id=int(sent_id),
                        thread_id=thread_id,
                        msg_uid=msg_uid,
                        svr_id=svr_id,
                        header_html=remembered_hdr,
                        audio_bytes=ogg_bytes or raw,
                    ),
                    name="auto-voice-stt",
                )

    async def _download_sticker_cdn(
        self,
        cdn_url: str,
        *,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> bytes | None:
        url = (cdn_url or "").strip()
        if not is_safe_public_url(url):
            return None
        client = self._get_http_client()
        try:
            async with client.stream(
                "GET",
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; WeChatLinuxBridge/0.2)"},
                follow_redirects=True,
                timeout=8.0,
            ) as resp:
                if resp.status_code >= 400:
                    return None
                if not is_safe_public_url(str(resp.url)):
                    return None
                content_length = resp.headers.get("content-length")
                if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                    return None
                buf = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > max_bytes:
                        return None
                    buf.extend(chunk)
                return bytes(buf) if buf else None
        except Exception:
            return None

    async def _normalize_sticker_candidate(
        self,
        raw: bytes,
        *,
        preset_mime: str = "",
        aes_key: str = "",
        source_label: str = "local_cache",
        md5_prefix: str = "",
        full_md5: str = "",
    ) -> tuple[bytes, str, str] | None:
        """Validate/decrypt raw sticker bytes by magic header & decode check, returning `(bytes, mime, filename)`."""
        import tg_bridge.core as _core_mod

        if not raw:
            return None

        payload = raw
        fmt = sniff_sticker_format(payload)
        if fmt is None and aes_key:
            decrypted = await asyncio.to_thread(decrypt_wechat_emoticon_aes, payload, aes_key)
            if decrypted is not None:
                payload = decrypted
                fmt = sniff_sticker_format(payload)
                log.info(
                    "Decrypted WeChat emoticon payload: source=%s md5=%s format=%s size=%d",
                    source_label,
                    md5_prefix or "-",
                    fmt or "unknown",
                    len(payload),
                )

        if fmt is None:
            log.warning(
                "Rejected invalid sticker payload (unrecognized magic): source=%s md5=%s size=%d preset_mime=%s",
                source_label,
                md5_prefix or "-",
                len(raw),
                preset_mime or "-",
            )
            return None

        if fmt == "wxgf":
            wxgf_raw = payload[1:] if (len(payload) >= 9 and payload[1:5] == b"wxgf") else payload
            try:
                out_bytes, out_mime = await _core_mod.wxgf_to_sticker(wxgf_raw, ffmpeg_bin=self.ffmpeg_bin)
                if full_md5 and getattr(self, "sticker_cache", None) is not None:
                    await asyncio.to_thread(self.sticker_cache.put_by_wechat_md5, full_md5, wxgf_raw)
                out_name = "sticker.webm" if out_mime == "video/webm" else "sticker.webp"
                return out_bytes, out_mime, out_name
            except MediaConversionError as exc:
                log.warning(
                    "WXGF sticker transcode failed: source=%s md5=%s size=%d err=%s",
                    source_label,
                    md5_prefix or "-",
                    len(wxgf_raw),
                    exc,
                )
                return None

        if fmt == "webm":
            if len(payload) <= 256 * 1024:
                return payload, "video/webm", "sticker.webm"
            try:
                out_bytes, out_mime = await animated_to_webm_sticker(payload, ffmpeg_bin=self.ffmpeg_bin)
                if out_mime == "video/webm":
                    return out_bytes, "video/webm", "sticker.webm"
            except MediaConversionError as exc:
                log.warning(
                    "Oversized WebM sticker re-encode failed: source=%s md5=%s size=%d err=%s",
                    source_label,
                    md5_prefix or "-",
                    len(payload),
                    exc,
                )
            return None

        img_info = await asyncio.to_thread(probe_sticker_image, payload)
        if img_info is None:
            log.warning(
                "Rejected corrupted sticker image (Pillow decode failed): source=%s md5=%s format=%s size=%d",
                source_label,
                md5_prefix or "-",
                fmt,
                len(payload),
            )
            return None

        _pil_fmt, width, height, n_frames = img_info
        if full_md5 and getattr(self, "sticker_cache", None) is not None:
            await asyncio.to_thread(self.sticker_cache.put_by_wechat_md5, full_md5, payload)
        if fmt in ("gif", "webp") and n_frames > 1:
            try:
                out_bytes, out_mime = await animated_to_webm_sticker(payload, ffmpeg_bin=self.ffmpeg_bin)
                out_name = "sticker.webm" if out_mime == "video/webm" else "sticker.gif"
                return out_bytes, out_mime, out_name
            except MediaConversionError as exc:
                log.warning(
                    "Animated sticker WebM transcode failed: source=%s md5=%s format=%s size=%d err=%s",
                    source_label,
                    md5_prefix or "-",
                    fmt,
                    len(payload),
                    exc,
                )
                return None

        if fmt == "webp" and max(width, height) <= 512 and len(payload) <= 512 * 1024:
            return payload, "image/webp", "sticker.webp"

        try:
            webp_bytes = await asyncio.to_thread(normalize_static_sticker_webp, payload)
            return webp_bytes, "image/webp", "sticker.webp"
        except MediaConversionError as exc:
            log.warning(
                "Static sticker WebP normalization failed: source=%s md5=%s format=%s size=%d err=%s",
                source_label,
                md5_prefix or "-",
                fmt,
                len(payload),
                exc,
            )
            return None

    async def _deliver_sticker(
        self,
        *,
        data: dict[str, Any],
        thread_id: str,
        tg_chat: int,
        tg_topic: int = 0,
        send_kw: dict[str, Any],
        mentioned_me: bool = False,
        quote: dict[str, Any] | None = None,
        quote_mapped: bool = False,
    ) -> None:
        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        sender_name = str(data.get("sender_name") or "")
        media = dict(data.get("media")) if isinstance(data.get("media"), dict) else {}
        full_md5 = str(media.get("md5") or "").strip().lower()
        md5_prefix = full_md5[:8]

        hdr = format_sender_header(
            sender_name,
            is_group=is_group,
            is_sender=is_sender,
            mentioned_me=mentioned_me,
        ).rstrip("\n")
        quote_html = format_quote_blockquote(quote).rstrip("\n") if (quote and not quote_mapped) else ""
        pre_header_html = "\n".join(p for p in (hdr, quote_html) if p)

        resolved_sticker: tuple[bytes, str, str] | None = None
        attempted_download_or_decode = False

        # 1. Local WeChat media cache (validated by magic bytes / AES decrypt / Pillow & FFmpeg decode)
        aes_key = str(media.get("aes_key") or "").strip()
        if msg_uid:
            local_raw: bytes | None = None
            local_mime = str(media.get("mime") or "")
            with contextlib.suppress(WeChatdError):
                local_raw, dl_mime = await self.wechat.download_media(msg_uid, tier="full")
                if dl_mime:
                    local_mime = dl_mime
            if local_raw:
                attempted_download_or_decode = True
                resolved_sticker = await self._normalize_sticker_candidate(
                    local_raw,
                    preset_mime=local_mime,
                    aes_key=aes_key,
                    source_label="local_cache",
                    md5_prefix=md5_prefix,
                    full_md5=full_md5,
                )

        # Enrich CDN/AES metadata on-demand if local cache was missing or undecodable and URLs were omitted
        if (
            resolved_sticker is None
            and msg_uid
            and thread_id
            and not any(media.get(k) for k in ("cdn_url", "extern_url", "encrypt_url", "thumb_url"))
            and callable(getattr(self.wechat, "get_message_item", None))
        ):
            with contextlib.suppress(Exception):
                fresh_item = await self.wechat.get_message_item(thread_id, msg_uid=msg_uid, svr_id=svr_id)
                fresh_media = fresh_item.get("media") if isinstance(fresh_item, dict) else None
                if isinstance(fresh_media, dict):
                    for k in ("cdn_url", "extern_url", "encrypt_url", "thumb_url", "aes_key"):
                        if fresh_media.get(k) and not media.get(k):
                            media[k] = fresh_media[k]
                    aes_key = str(media.get("aes_key") or aes_key).strip()

        # 2. Multi-tier CDN fallback (`cdn_url` -> `extern_url` -> `encrypt_url` -> `thumb_url`)
        # 3. Local MD5 sticker cache fallback (recovers self-sent custom stickers whose WeChat cache file is encrypted)
        if resolved_sticker is None and full_md5 and getattr(self, "sticker_cache", None) is not None:
            cached_stk = await asyncio.to_thread(self.sticker_cache.get_by_wechat_md5, full_md5)
            if cached_stk:
                resolved_sticker = await self._normalize_sticker_candidate(
                    cached_stk,
                    preset_mime="",
                    source_label="sticker_cache",
                    md5_prefix=md5_prefix,
                )

        if resolved_sticker is None:
            seen_urls: set[str] = set()
            for url_field in ("cdn_url", "extern_url", "encrypt_url", "thumb_url"):
                cand_url = str(media.get(url_field) or "").strip()
                if not cand_url or cand_url in seen_urls:
                    continue
                seen_urls.add(cand_url)
                attempted_download_or_decode = True
                cdn_host = (urlparse(cand_url).hostname or "unknown").lower()
                cdn_raw = await self._download_sticker_cdn(cand_url)
                if not cdn_raw:
                    log.warning(
                        "Sticker CDN fallback download empty/failed: field=%s host=%s md5=%s",
                        url_field,
                        cdn_host,
                        md5_prefix or "-",
                    )
                    continue
                resolved_sticker = await self._normalize_sticker_candidate(
                    cdn_raw,
                    preset_mime="",
                    aes_key=aes_key,
                    source_label=f"cdn:{url_field}",
                    md5_prefix=md5_prefix,
                    full_md5=full_md5,
                )
                if resolved_sticker is not None:
                    log.info(
                        "Sticker CDN fallback succeeded: field=%s host=%s md5=%s in_size=%d out_mime=%s out_size=%d",
                        url_field,
                        cdn_host,
                        md5_prefix or "-",
                        len(cdn_raw),
                        resolved_sticker[1],
                        len(resolved_sticker[0]),
                    )
                    break

        # 3. Local MD5 sticker cache fallback (recovers self-sent custom stickers whose WeChat cache file is encrypted)
        if resolved_sticker is None and full_md5 and getattr(self, "sticker_cache", None) is not None:
            cached_stk = await asyncio.to_thread(self.sticker_cache.get_by_wechat_md5, full_md5)
            if cached_stk:
                resolved_sticker = await self._normalize_sticker_candidate(
                    cached_stk,
                    preset_mime="",
                    source_label="sticker_cache",
                    md5_prefix=md5_prefix,
                )

        if resolved_sticker is None:
            fallback_tag = "🙂 [动态表情，下载失败]" if attempted_download_or_decode else "🙂 [表情]"
            if is_sender and self._can_send_as_user(need_file=False):
                user_reply_to, user_quote_mapped = self._resolve_user_reply_target(
                    thread_id=thread_id,
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    quote=quote,
                    bot_reply_to=send_kw.get("reply_to"),
                    bot_quote_mapped=quote_mapped,
                )
                u_quote = format_quote_blockquote(quote).rstrip("\n") if (quote and not user_quote_mapped) else ""
                u_text = f"{u_quote}\n{fallback_tag}" if u_quote else fallback_tag
                try:
                    sent_u = await self._send_user_html_chunked(
                        tg_chat,
                        u_text,
                        reply_to=user_reply_to,
                        silent=bool(send_kw.get("silent", False)),
                    )
                    self._record_user_card_msg(
                        sent_u,
                        tg_chat=tg_chat,
                        thread_id=thread_id,
                        msg_uid=msg_uid,
                        svr_id=svr_id,
                        sender_name="我",
                        snippet_text="[表情]",
                    )
                    return
                except Exception as exc:
                    if is_topic_deleted_error(exc) or is_transient_error(exc):
                        raise
                    log.debug("Could not send mobile sticker fallback text via user (%s); falling back to bot", exc)
            text = f"{pre_header_html + chr(10) if pre_header_html else ''}{fallback_tag}"
            sent = await send_html_chunked(self.bot, tg_chat, text, **send_kw)
            self._record_tg_msg(sent, tg_chat=tg_chat, thread_id=thread_id, msg_uid=msg_uid, svr_id=svr_id)
            return

        cached_bytes, cached_mime, out_filename = resolved_sticker
        buf = io.BytesIO(cached_bytes)
        buf.name = out_filename

        is_native_sticker = cached_mime in ("video/webm", "image/webp")
        sticker_attrs: list[Any] = []
        if is_native_sticker:
            sticker_alt = self.config.sticker_pack_emoji or "😊"
            sticker_attrs = [
                types.DocumentAttributeSticker(
                    alt=sticker_alt,
                    stickerset=types.InputStickerSetEmpty(),
                ),
            ]
            if cached_mime == "video/webm":
                v_w, v_h, v_dur = probe_webm_video_meta(cached_bytes)
                sticker_attrs.append(
                    types.DocumentAttributeVideo(
                        duration=float(v_dur),
                        w=int(v_w),
                        h=int(v_h),
                        round_message=False,
                        supports_streaming=True,
                        nosound=True,
                    )
                )
            else:
                dims = await asyncio.to_thread(probe_image_dimensions, cached_bytes)
                s_w, s_h = dims if dims is not None else (512, 512)
                sticker_attrs.append(types.DocumentAttributeImageSize(w=int(s_w), h=int(s_h)))
            sticker_attrs.append(types.DocumentAttributeFilename(file_name=out_filename))

        sent: Any | None = None
        sent_by_user = False
        if is_sender and self._can_send_as_user(need_file=True):
            user_reply_to, user_quote_mapped = self._resolve_user_reply_target(
                thread_id=thread_id,
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                quote=quote,
                bot_reply_to=send_kw.get("reply_to"),
                bot_quote_mapped=quote_mapped,
            )
            u_quote = format_quote_blockquote(quote).rstrip("\n") if (quote and not user_quote_mapped) else ""
            silent = bool(send_kw.get("silent", False))
            try:
                if is_native_sticker:
                    u_stk_reply_to = user_reply_to
                    if u_quote:
                        q_sent = await self._send_user_html_chunked(
                            tg_chat,
                            u_quote,
                            reply_to=user_reply_to,
                            silent=True,
                        )
                        q_id = getattr(q_sent, "id", None)
                        if q_id is not None:
                            u_stk_reply_to = int(q_id)
                    u_stk_kw: dict[str, Any] = {"silent": silent}
                    if u_stk_reply_to is not None:
                        u_stk_kw["reply_to"] = u_stk_reply_to
                    u_buf = io.BytesIO(cached_bytes)
                    u_buf.name = out_filename
                    try:
                        sent = await self._send_as_user_guarded(
                            tg_chat,
                            lambda: self.user.send_file(
                                tg_chat,
                                u_buf,
                                caption=None,
                                mime_type=cached_mime,
                                attributes=sticker_attrs,
                                nosound_video=(cached_mime == "video/webm"),
                                **u_stk_kw,
                            ),
                            has_media=True,
                        )
                    except errors.RPCError as exc:
                        if is_topic_deleted_error(exc) or is_transient_error(exc):
                            raise
                        log.info(
                            "Telegram refused user native sticker (%s); falling back to user media upload",
                            exc,
                        )
                        fb_buf = io.BytesIO(cached_bytes)
                        fb_buf.name = out_filename
                        sent = await self._send_user_media_with_safe_caption(
                            tg_chat,
                            fb_buf,
                            caption=None,
                            reply_to=u_stk_reply_to,
                            silent=silent,
                        )
                else:
                    u_buf = io.BytesIO(cached_bytes)
                    u_buf.name = out_filename
                    sent = await self._send_user_media_with_safe_caption(
                        tg_chat,
                        u_buf,
                        caption=u_quote or None,
                        reply_to=user_reply_to,
                        silent=silent,
                    )
                sent_by_user = True
            except Exception as exc:
                if is_topic_deleted_error(exc) or is_transient_error(exc):
                    raise
                log.debug("Could not send mobile sticker via user client (%s); falling back to bot", exc)
                sent = None
                sent_by_user = False

        if not sent_by_user:
            if is_native_sticker:
                sticker_send_kw = {k: v for k, v in send_kw.items() if k != "parse_mode"}
                # Option A: Telegram native stickers do not render captions; when group/self header (or quote)
                # is non-empty, send a silent header line first and link the borderless sticker right below it.
                if pre_header_html:
                    hdr_kw = dict(send_kw)
                    hdr_kw["silent"] = True
                    hdr_sent = await send_html_chunked(self.bot, tg_chat, pre_header_html, **hdr_kw)
                    hdr_msg_id = getattr(hdr_sent, "id", None)
                    if hdr_msg_id is not None:
                        sticker_send_kw["reply_to"] = int(hdr_msg_id)

                try:
                    sent = await self.bot.send_file(
                        tg_chat,
                        buf,
                        caption=None,
                        mime_type=cached_mime,
                        attributes=sticker_attrs,
                        nosound_video=(cached_mime == "video/webm"),
                        **sticker_send_kw,
                    )
                except errors.RPCError as exc:
                    if is_topic_deleted_error(exc) or is_transient_error(exc):
                        raise
                    log.info("Telegram refused native sticker (%s); falling back to media/animation upload", exc)
                    fb_buf = io.BytesIO(cached_bytes)
                    fb_buf.name = out_filename
                    fb_kw = dict(send_kw)
                    if "reply_to" in sticker_send_kw:
                        fb_kw["reply_to"] = sticker_send_kw["reply_to"]
                    if out_filename.lower().endswith((".webp", ".tgs")):
                        fb_kw["force_document"] = True
                    sent = await send_media_with_safe_caption(
                        self.bot,
                        tg_chat,
                        fb_buf,
                        caption=None,
                        short_header=None,
                        **fb_kw,
                    )
            else:
                # Verified decodable animated GIF fallback (`sticker.gif`)
                sent = await send_media_with_safe_caption(
                    self.bot,
                    tg_chat,
                    buf,
                    caption=pre_header_html or None,
                    short_header=hdr or None,
                    **send_kw,
                )

        if sent_by_user:
            self._record_user_card_msg(
                sent,
                tg_chat=tg_chat,
                thread_id=thread_id,
                msg_uid=msg_uid,
                svr_id=svr_id,
                sender_name="我",
                snippet_text="[表情]",
            )
        else:
            self._record_tg_msg(
                sent,
                tg_chat=tg_chat,
                thread_id=thread_id,
                msg_uid=msg_uid,
                svr_id=svr_id,
                sender_name=sender_name,
                snippet_text="[表情]",
            )
        sent_id = getattr(sent, "id", None)
        if sent_id is not None:
            self._recent_stickers[(int(tg_chat), int(sent_id))] = (cached_bytes, cached_mime)

        auto_mode = self.config.sticker_pack_auto
        if (
            not is_sender
            and auto_mode in ("all", "direct")
            and (auto_mode == "all" or not is_group)
            and self.store.owner is not None
        ):
            self._spawn_bg_task(
                self._auto_collect_sticker(cached_bytes, cached_mime),
                name="auto-sticker-collect",
            )

    async def _auto_collect_sticker(self, raw_bytes: bytes, mime: str) -> None:
        owner = self.store.owner
        if owner is None:
            return
        try:
            bot_me = await self._ensure_bot_identity()
            bot_username = str(getattr(bot_me, "username", "") or "bot")
            await self.sticker_packs.collect_sticker(
                owner_id=int(owner),
                bot_username=bot_username,
                raw_bytes=raw_bytes,
                mime=mime,
                kind="auto",
                title_prefix=self.config.sticker_pack_title_prefix,
                default_emoji=self.config.sticker_pack_emoji,
                is_auto=True,
            )
        except Exception as exc:
            log.debug("Background auto-collect sticker skipped: %s", exc)

    # --- message.revoked --------------------------------------------------
    async def _handle_message_revoked(self, data: dict[str, Any]) -> None:
        thread_id = str(data.get("thread_id") or "").strip()
        svr_id = str(data.get("svr_id") or "").strip()
        replace_text = str(data.get("replace_text") or "")
        if not thread_id or self.is_skipped_thread(thread_id):
            return
        if svr_id and (thread_id, svr_id) in self._tg_recalls:
            self._tg_recalls.discard((thread_id, svr_id))
            return

        hit = self.store.tg_for_wx(thread_id, None, svr_id, side="bot") if svr_id else None
        notice = format_revoke_notice(replace_text)
        if hit:
            tg_chat, tg_msg = hit
            await send_html_chunked(self.bot, tg_chat, notice, reply_to=tg_msg, parse_mode="html")
            return

        existing_topic = self.store.topic_for_thread(thread_id)
        if existing_topic:
            chat_id, topic_id = existing_topic
            kw: dict[str, Any] = {"parse_mode": "html"}
            if topic_id > 0:
                kw["reply_to"] = topic_id
            await send_html_chunked(self.bot, chat_id, notice, **kw)
            return
        existing_chat = self.store.chat_for_thread(thread_id)
        if existing_chat is not None:
            await send_html_chunked(self.bot, existing_chat, notice, parse_mode="html")
