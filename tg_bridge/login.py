"""Zero-plaintext Telegram inline numpad login + WeChat `/login` QR & `auth.changed` flow."""
from __future__ import annotations

import base64
import io
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from telethon import Button
from telethon.errors import SessionPasswordNeededError

from .client import WeChatdClient
from .store import Store

log = logging.getLogger(__name__)

NUMPAD_PREFIX = "tglogin:"


def build_numpad_buttons(*, allow_plus: bool = True) -> list[list[Any]]:
    """Build Telethon inline keyboard rows for zero-plaintext phone / OTP entry."""
    bottom_left = Button.inline("+", f"{NUMPAD_PREFIX}d:+") if allow_plus else Button.inline("·", f"{NUMPAD_PREFIX}noop")
    return [
        [
            Button.inline("1", f"{NUMPAD_PREFIX}d:1"),
            Button.inline("2", f"{NUMPAD_PREFIX}d:2"),
            Button.inline("3", f"{NUMPAD_PREFIX}d:3"),
        ],
        [
            Button.inline("4", f"{NUMPAD_PREFIX}d:4"),
            Button.inline("5", f"{NUMPAD_PREFIX}d:5"),
            Button.inline("6", f"{NUMPAD_PREFIX}d:6"),
        ],
        [
            Button.inline("7", f"{NUMPAD_PREFIX}d:7"),
            Button.inline("8", f"{NUMPAD_PREFIX}d:8"),
            Button.inline("9", f"{NUMPAD_PREFIX}d:9"),
        ],
        [
            bottom_left,
            Button.inline("0", f"{NUMPAD_PREFIX}d:0"),
            Button.inline("⌫", f"{NUMPAD_PREFIX}bs"),
        ],
        [
            Button.inline("✅ 确认", f"{NUMPAD_PREFIX}ok"),
            Button.inline("❌ 取消", f"{NUMPAD_PREFIX}cancel"),
        ],
    ]


@dataclass
class NumpadSession:
    stage: str = "idle"  # idle | phone | code | password | done
    phone: str = ""
    code: str = ""
    phone_code_hash: str = ""
    owner_id: int = 0
    prompt_msg_id: int | None = None
    last_error: str = ""


class TelegramLoginFlow:
    """Inline numpad state machine for signing in the Telethon `user` client without plaintext OTPs."""

    def __init__(self, user_client: Any, bot_client: Any) -> None:
        self.user = user_client
        self.bot = bot_client
        self.session = NumpadSession()

    @property
    def active(self) -> bool:
        return self.session.stage in ("phone", "code", "password")

    def render_prompt(self) -> tuple[str, list[list[Any]] | None]:
        s = self.session
        err = f"\n⚠️ {s.last_error}" if s.last_error else ""
        if s.stage == "phone":
            shown = s.phone or "（请点击下方数字键盘输入，含国家码如 +86...）"
            text = (
                "🔐 <b>Telegram 个人号登录（零明文键盘）</b>\n"
                f"手机号：<code>{shown}</code>{err}"
            )
            return text, build_numpad_buttons(allow_plus=True)
        if s.stage == "code":
            spaced = " ".join(s.code) if s.code else "（请点击下方数字键盘输入验证码）"
            text = (
                "🔑 <b>请输入 Telegram 登录验证码</b>\n"
                "为防止 Telegram 将聊天下发验证码判为泄露，请<b>仅使用下方按钮</b>输入：\n"
                f"验证码：<code>{spaced}</code>{err}"
            )
            return text, build_numpad_buttons(allow_plus=False)
        if s.stage == "password":
            text = (
                "🛡️ <b>两步验证 (2FA)</b>\n"
                f"请直接发送两步验证密码（收到后将<b>立即删除</b>你的密码消息）：{err}"
            )
            return text, None
        if s.stage == "done":
            return "✅ <b>Telegram 个人号登录成功！</b>", None
        return "已取消 Telegram 登录。", None

    async def start(self, owner_id: int) -> tuple[str, list[list[Any]] | None]:
        self.session = NumpadSession(stage="phone", owner_id=owner_id)
        text, buttons = self.render_prompt()
        if self.bot is not None:
            msg = await self.bot.send_message(owner_id, text, buttons=buttons, parse_mode="html")
            self.session.prompt_msg_id = getattr(msg, "id", None)
        return text, buttons

    async def handle_callback(self, callback_data: str | bytes, *, sender_id: int | None = None) -> tuple[str, list[list[Any]] | None]:
        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(NUMPAD_PREFIX):
            return self.render_prompt()
        if sender_id is not None and self.session.owner_id and sender_id != self.session.owner_id:
            return "无权操作此登录会话。", None

        action = raw[len(NUMPAD_PREFIX) :]
        s = self.session
        s.last_error = ""

        if action == "noop":
            return self.render_prompt()

        if action == "cancel":
            self.session = NumpadSession(stage="idle")
            return self.render_prompt()

        if action.startswith("d:"):
            ch = action[2:]
            if s.stage == "phone":
                if ch == "+" and not s.phone:
                    s.phone += "+"
                elif ch.isdigit() and len(s.phone) < 20:
                    s.phone += ch
            elif s.stage == "code":
                if ch.isdigit() and len(s.code) < 10:
                    s.code += ch
            return self.render_prompt()

        if action == "bs":
            if s.stage == "phone":
                s.phone = s.phone[:-1]
            elif s.stage == "code":
                s.code = s.code[:-1]
            return self.render_prompt()

        if action == "ok":
            if s.stage == "phone":
                if len(s.phone.lstrip("+")) < 6:
                    s.last_error = "手机号长度不足，请继续输入。"
                    return self.render_prompt()
                try:
                    if not self.user.is_connected():
                        await self.user.connect()
                    sent = await self.user.send_code_request(s.phone)
                    s.phone_code_hash = str(getattr(sent, "phone_code_hash", ""))
                    s.stage = "code"
                    s.code = ""
                except Exception as exc:
                    s.last_error = f"发送验证码失败：{exc}"
                return self.render_prompt()

            if s.stage == "code":
                if len(s.code) < 4:
                    s.last_error = "验证码长度不足，请继续输入。"
                    return self.render_prompt()
                try:
                    await self.user.sign_in(
                        phone=s.phone,
                        code=s.code,
                        phone_code_hash=s.phone_code_hash,
                    )
                    s.stage = "done"
                    s.code = ""
                except SessionPasswordNeededError:
                    s.stage = "password"
                    s.code = ""
                except Exception as exc:
                    s.last_error = f"验证码校验失败：{exc}"
                    s.code = ""
                return self.render_prompt()

        return self.render_prompt()

    async def handle_password_message(
        self,
        password: str,
        *,
        sender_id: int | None = None,
        delete_message: Callable[[], Awaitable[Any]] | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """Accept 2FA password from owner DM and immediately delete the plaintext message."""
        if delete_message is not None:
            try:
                await delete_message()
            except Exception:
                log.warning("Failed to delete 2FA password message", exc_info=True)

        if self.session.stage != "password":
            return self.render_prompt()
        if sender_id is not None and self.session.owner_id and sender_id != self.session.owner_id:
            return "无权操作此登录会话。", None

        self.session.last_error = ""
        try:
            await self.user.sign_in(password=password)
            self.session.stage = "done"
        except Exception as exc:
            self.session.last_error = f"2FA 密码错误：{exc}"
        return self.render_prompt()


class WeChatLoginFlow:
    """Drives `/login` QR push via `POST /v1/auth/login` and auto-updates on `auth.changed`."""

    def __init__(self, wechat: WeChatdClient, bot: Any, store: Store) -> None:
        self.wechat = wechat
        self.bot = bot
        self.store = store
        self.active_qr_message: tuple[int, int] | None = None

    async def trigger_login(self, chat_id: int) -> dict[str, Any]:
        """Request login QR / one-click relogin from `wechatd` and push result to `chat_id`."""
        res = await self.wechat.auth_login()
        login_state = str(res.get("login_state") or "offline")
        action = str(res.get("action") or "")
        message = str(res.get("message") or "")
        img_b64 = str(res.get("image_png_b64") or "").strip()

        if login_state == "online":
            text = f"✅ 微信已在线。{f'（{message}）' if message else ''}"
            await self.bot.send_message(chat_id, text, parse_mode="html")
            self.active_qr_message = None
            return res

        caption_lines = [f"📱 <b>微信登录状态</b>：<code>{login_state}</code>"]
        if action:
            caption_lines.append(f"动作：<code>{action}</code>")
        if message:
            caption_lines.append(message)
        if login_state == "qr_ready":
            caption_lines.append("请使用手机微信扫码登录，登录成功后本消息会自动更新。")
        elif login_state == "confirm_wait":
            caption_lines.append("请在手机微信上点击确认登录。")
        caption = "\n".join(caption_lines)

        if img_b64:
            png_bytes = base64.b64decode(img_b64)
            buf = io.BytesIO(png_bytes)
            buf.name = "wechat_login_qr.png"
            sent = await self.bot.send_file(chat_id, buf, caption=caption, parse_mode="html")
        else:
            sent = await self.bot.send_message(chat_id, caption, parse_mode="html")

        msg_id = getattr(sent, "id", None)
        if msg_id is not None:
            self.active_qr_message = (int(chat_id), int(msg_id))
        return res

    async def on_auth_changed(self, data: dict[str, Any]) -> None:
        """React to `auth.changed` SSE events from `wechatd`."""
        login_state = str(data.get("login_state") or "")
        wxid = str(data.get("wxid") or "")
        nickname = str(data.get("nickname") or "")
        if wxid:
            self.store.set("self_wxid", wxid)

        if login_state == "online":
            who = f"{nickname} ({wxid})" if nickname and wxid else (nickname or wxid or "已登录")
            notice = f"✅ <b>微信登录成功</b>：{who}"
            if self.active_qr_message is not None:
                chat_id, msg_id = self.active_qr_message
                self.active_qr_message = None
                try:
                    await self.bot.edit_message(chat_id, msg_id, notice, parse_mode="html")
                    return
                except Exception:
                    log.debug("Failed to edit QR message; falling back to send_message", exc_info=True)
            owner = self.store.owner
            if owner:
                await self.bot.send_message(owner, notice, parse_mode="html")
        elif login_state in ("offline", "security_verify"):
            owner = self.store.owner
            if owner:
                hint = "请发送 /login 重新扫码或使用 /screen /vnc 排查。"
                await self.bot.send_message(
                    owner,
                    f"⚠️ <b>微信状态变更</b>：<code>{login_state}</code>\n{hint}",
                    parse_mode="html",
                )
