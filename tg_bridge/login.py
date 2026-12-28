"""Pairing guard, zero-plaintext Telegram numpad + QR login, and WeChat `/login` QR flow."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import segno
from telethon import Button
from telethon.errors import SessionPasswordNeededError

from .client import WeChatdClient
from .store import Store

log = logging.getLogger(__name__)

NUMPAD_PREFIX = "tglogin:"
RELAY_NUMPAD_PREFIX = "tgrelay:"
MAX_PAIRING_FAILURES = 10


def render_qr_png(url: str, *, scale: int = 8, border: int = 2) -> bytes:
    """Render a URL/token string into a crisp monochrome PNG QR image using `segno`."""
    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=scale, border=border)
    return buf.getvalue()


class PairingGuard:
    """One-time pairing code guard protecting initial `/login <code>` owner claim against hijack."""

    def __init__(self, *, max_failures: int = MAX_PAIRING_FAILURES) -> None:
        self.max_failures = max(1, int(max_failures))
        self.code: str | None = None
        self.failures: int = 0

    @property
    def active(self) -> bool:
        return self.code is not None

    @property
    def locked(self) -> bool:
        return self.active and self.failures >= self.max_failures

    def start(self, *, bot_username: str = "", reason: str = "Bridge has no owner yet.") -> str:
        self.code = secrets.token_hex(4)
        self.failures = 0
        bot_tag = f"@{bot_username.lstrip('@')}" if bot_username else "your bot"
        banner = "=" * 64
        log.warning(
            "\n%s\n  %s\n  Open a private chat with %s and send:\n\n"
            "      /login %s\n\n  PAIRING CODE: %s\n%s",
            banner,
            reason,
            bot_tag,
            self.code,
            self.code,
            banner,
        )
        return self.code

    def clear(self) -> None:
        self.code = None
        self.failures = 0

    def verify(self, supplied: str, *, sender_id: int | None = None) -> tuple[bool, str]:
        """Verify `supplied` pairing code in constant time. Clears guard on match."""
        if not self.active or self.code is None:
            return True, ""
        if self.locked:
            return (
                False,
                "🔒 配对码连续输错次数过多，已锁定。请重启 <code>tg-bridge</code> 容器生成新配对码。",
            )
        candidate = (supplied or "").strip().lower()
        expected = self.code.lower()
        if not candidate or not secrets.compare_digest(candidate, expected):
            self.failures += 1
            log.warning(
                "Wrong pairing code from Telegram user %s (%d/%d)",
                sender_id,
                self.failures,
                self.max_failures,
            )
            if self.locked:
                return (
                    False,
                    "🔒 配对码连续输错次数过多，已锁定。请重启 <code>tg-bridge</code> 容器生成新配对码。",
                )
            return (
                False,
                f"❌ 配对码不正确（{self.failures}/{self.max_failures}）。"
                "请在服务器日志中查看（<code>docker compose logs tg-bridge | grep \"PAIRING CODE\"</code>）。",
            )
        self.clear()
        return True, "✅ 配对验证通过！"


def build_numpad_buttons(
    *,
    allow_plus: bool = True,
    allow_qr_switch: bool = False,
    prefix: str = NUMPAD_PREFIX,
) -> list[list[Any]]:
    """Build Telethon inline keyboard rows for zero-plaintext phone / OTP entry."""
    bottom_left = Button.inline("+", f"{prefix}d:+") if allow_plus else Button.inline("🗑", f"{prefix}clr")
    rows: list[list[Any]] = [
        [
            Button.inline("1", f"{prefix}d:1"),
            Button.inline("2", f"{prefix}d:2"),
            Button.inline("3", f"{prefix}d:3"),
        ],
        [
            Button.inline("4", f"{prefix}d:4"),
            Button.inline("5", f"{prefix}d:5"),
            Button.inline("6", f"{prefix}d:6"),
        ],
        [
            Button.inline("7", f"{prefix}d:7"),
            Button.inline("8", f"{prefix}d:8"),
            Button.inline("9", f"{prefix}d:9"),
        ],
        [
            bottom_left,
            Button.inline("0", f"{prefix}d:0"),
            Button.inline("⌫", f"{prefix}bs"),
        ],
        [
            Button.inline("✅ 确认", f"{prefix}ok"),
            Button.inline("❌ 取消", f"{prefix}cancel"),
        ],
    ]
    if allow_qr_switch:
        rows.append([Button.inline("📷 切换扫码登录", f"{prefix}qr")])
    return rows


def build_method_buttons(*, prefix: str = NUMPAD_PREFIX) -> list[list[Any]]:
    return [
        [Button.inline("🔢 数字键盘验证码登录（推荐）", f"{prefix}phone")],
        [Button.inline("📷 手机 Telegram 扫码登录", f"{prefix}qr")],
        [Button.inline("❌ 取消", f"{prefix}cancel")],
    ]


def build_qr_buttons(*, prefix: str = NUMPAD_PREFIX) -> list[list[Any]]:
    return [
        [
            Button.inline("🔄 刷新二维码", f"{prefix}qr"),
            Button.inline("🔢 改用数字键盘", f"{prefix}phone"),
        ],
        [Button.inline("❌ 取消", f"{prefix}cancel")],
    ]


@dataclass
class NumpadSession:
    stage: str = "idle"  # idle | method | phone | code | qr | password | done
    phone: str = ""
    code: str = ""
    phone_code_hash: str = ""
    owner_id: int = 0
    prompt_msg_id: int | None = None
    qr_msg_id: int | None = None
    last_error: str = ""


class TelegramLoginFlow:
    """Inline numpad + QR state machine for signing in a Telethon MTProto user client."""

    def __init__(
        self,
        user_client: Any,
        bot_client: Any,
        *,
        prefix: str = NUMPAD_PREFIX,
        account_title: str = "Telegram 个人号",
        account_purpose: str = "用于开启静默自动建群与多连接大文件传输",
        qr_retry_cmd: str = "/login tg qr",
        on_authorized: Callable[[], None] | None = None,
        validate_authorized: Callable[[], Awaitable[str | None]] | None = None,
        qr_wait_timeout: float = 30.0,
        qr_max_refreshes: int = 4,
    ) -> None:
        self.user = user_client
        self.bot = bot_client
        self.prefix = prefix
        self.account_title = account_title
        self.account_purpose = account_purpose
        self.qr_retry_cmd = qr_retry_cmd
        self.session = NumpadSession()
        self.on_authorized = on_authorized
        self.validate_authorized = validate_authorized
        self.qr_wait_timeout = qr_wait_timeout
        self.qr_max_refreshes = qr_max_refreshes
        self._qr_task: asyncio.Task[Any] | None = None

    @property
    def active(self) -> bool:
        return self.session.stage in ("method", "phone", "code", "qr", "password")

    def _cancel_qr_task(self) -> None:
        task, self._qr_task = self._qr_task, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _cleanup_qr_message(self) -> None:
        qr_mid = self.session.qr_msg_id
        owner_id = self.session.owner_id
        self.session.qr_msg_id = None
        if qr_mid is not None and owner_id and self.bot is not None and hasattr(self.bot, "delete_messages"):
            with contextlib.suppress(Exception):
                await self.bot.delete_messages(owner_id, [qr_mid])

    async def stop(self) -> None:
        task, self._qr_task = self._qr_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _finalize_authorized(self) -> bool:
        if callable(self.validate_authorized):
            err_msg = await self.validate_authorized()
            if err_msg:
                self.session.stage = "phone"
                self.session.phone = ""
                self.session.code = ""
                self.session.last_error = err_msg
                return False
        self.session.stage = "done"
        self.session.code = ""
        if callable(self.on_authorized):
            with contextlib.suppress(Exception):
                self.on_authorized()
        return True

    def render_prompt(self) -> tuple[str, list[list[Any]] | None]:
        s = self.session
        err = f"\n⚠️ {s.last_error}" if s.last_error else ""
        if s.stage == "method":
            text = (
                f"🔐 <b>{self.account_title}登录</b>\n"
                f"请选择登录方式（{self.account_purpose}）："
                f"{err}"
            )
            return text, build_method_buttons(prefix=self.prefix)
        if s.stage == "phone":
            shown = s.phone or "（请点击下方数字键盘输入，含国家码如 +86...）"
            can_qr = callable(getattr(self.user, "qr_login", None))
            text = (
                f"🔐 <b>{self.account_title}登录（零明文键盘）</b>\n"
                f"手机号：<code>{shown}</code>{err}"
            )
            return text, build_numpad_buttons(allow_plus=True, allow_qr_switch=can_qr, prefix=self.prefix)
        if s.stage == "code":
            spaced = " ".join(s.code) if s.code else "（请点击下方数字键盘输入验证码）"
            text = (
                f"🔑 <b>请输入 {self.account_title} 登录验证码</b>\n"
                "为防止 Telegram 将聊天下发验证码判为泄露，请<b>仅使用下方按钮</b>输入：\n"
                f"验证码：<code>{spaced}</code>{err}"
            )
            return text, build_numpad_buttons(allow_plus=False, prefix=self.prefix)
        if s.stage == "qr":
            text = (
                f"📷 <b>{self.account_title}扫码登录</b>\n"
                "请在电脑/平板打开本对话，使用该账号对应的手机 Telegram：\n"
                f"<b>设置 → 设备 → 关联桌面设备</b> 扫描二维码。{err}"
            )
            return text, build_qr_buttons(prefix=self.prefix)
        if s.stage == "password":
            text = (
                f"🛡️ <b>{self.account_title} 两步验证 (2FA)</b>\n"
                f"请直接发送两步验证密码（收到后将<b>立即删除</b>你的密码消息）：{err}"
            )
            return text, None
        if s.stage == "done":
            return f"✅ <b>{self.account_title}登录成功！</b>", None
        return f"已取消 {self.account_title} 登录。", None

    async def start(self, owner_id: int, *, method: str = "phone") -> tuple[str, list[list[Any]] | None]:
        """Start Telegram user login flow (`method`: `'phone'` | `'qr'` | `'choose'`)."""
        self._cancel_qr_task()
        await self._cleanup_qr_message()

        chosen = (method or "phone").strip().lower()
        if chosen == "qr":
            self.session = NumpadSession(stage="phone", owner_id=owner_id)
            return await self._start_qr_flow(owner_id)

        stage = "method" if chosen in ("choose", "method") else "phone"
        self.session = NumpadSession(stage=stage, owner_id=owner_id)
        text, buttons = self.render_prompt()
        if self.bot is not None:
            msg = await self.bot.send_message(owner_id, text, buttons=buttons, parse_mode="html")
            self.session.prompt_msg_id = getattr(msg, "id", None)
        return text, buttons

    async def _start_qr_flow(self, owner_id: int) -> tuple[str, list[list[Any]] | None]:
        self._cancel_qr_task()
        await self._cleanup_qr_message()
        qr_fn = getattr(self.user, "qr_login", None)
        if not callable(qr_fn):
            self.session.stage = "phone"
            self.session.last_error = "当前客户端不支持扫码登录，请使用数字键盘输入手机号。"
            return self.render_prompt()

        try:
            if not self.user.is_connected():
                await self.user.connect()
            qr_login = await qr_fn()
        except Exception as exc:
            self.session.stage = "phone"
            self.session.last_error = f"生成登录二维码失败：{exc}"
            return self.render_prompt()

        self.session.stage = "qr"
        self.session.owner_id = owner_id
        self.session.last_error = ""
        caption, buttons = self.render_prompt()

        if self.bot is not None:
            png_bytes = render_qr_png(str(qr_login.url))
            buf = io.BytesIO(png_bytes)
            buf.name = "tg_qr_login.png"
            sent = await self.bot.send_file(owner_id, buf, caption=caption, buttons=buttons, parse_mode="html")
            self.session.qr_msg_id = getattr(sent, "id", None)

        self._qr_task = asyncio.create_task(self._watch_qr_login(qr_login, owner_id))
        return caption, buttons

    async def _watch_qr_login(self, qr_login: Any, owner_id: int) -> None:
        refreshes = 0
        while self.session.stage == "qr" and self.session.owner_id == owner_id:
            try:
                await qr_login.wait(timeout=self.qr_wait_timeout)
                ok = await self._finalize_authorized()
                await self._cleanup_qr_message()
                if self.bot is not None:
                    out_text, out_btns = self.render_prompt()
                    await self.bot.send_message(
                        owner_id,
                        out_text,
                        buttons=None if ok else out_btns,
                        parse_mode="html",
                    )
                return
            except SessionPasswordNeededError:
                self.session.stage = "password"
                self.session.last_error = ""
                await self._cleanup_qr_message()
                if self.bot is not None:
                    pw_text, _ = self.render_prompt()
                    await self.bot.send_message(owner_id, pw_text, parse_mode="html")
                return
            except TimeoutError:
                refreshes += 1
                if refreshes > self.qr_max_refreshes or not callable(getattr(qr_login, "recreate", None)):
                    self.session.stage = "idle"
                    await self._cleanup_qr_message()
                    if self.bot is not None:
                        await self.bot.send_message(
                            owner_id,
                            f"⌛ {self.account_title} 登录二维码已过期，发送 <code>{self.qr_retry_cmd}</code> 可重新获取。",
                            parse_mode="html",
                        )
                    return
                try:
                    await qr_login.recreate()
                    await self._cleanup_qr_message()
                    if self.bot is not None:
                        caption, buttons = self.render_prompt()
                        buf = io.BytesIO(render_qr_png(str(qr_login.url)))
                        buf.name = "tg_qr_login.png"
                        sent = await self.bot.send_file(
                            owner_id, buf, caption=caption, buttons=buttons, parse_mode="html",
                        )
                        self.session.qr_msg_id = getattr(sent, "id", None)
                except Exception as exc:
                    log.warning("Failed to refresh Telegram login QR: %s", exc)
                    self.session.stage = "idle"
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.session.stage = "phone"
                self.session.last_error = f"扫码登录失败：{exc}"
                await self._cleanup_qr_message()
                if self.bot is not None:
                    txt, btns = self.render_prompt()
                    await self.bot.send_message(owner_id, txt, buttons=btns, parse_mode="html")
                return

    async def handle_callback(
        self, callback_data: str | bytes, *, sender_id: int | None = None
    ) -> tuple[str, list[list[Any]] | None]:
        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(self.prefix):
            return self.render_prompt()
        if sender_id is not None and self.session.owner_id and sender_id != self.session.owner_id:
            return "无权操作此登录会话。", None

        action = raw[len(self.prefix) :]
        s = self.session
        s.last_error = ""

        if action == "noop":
            return self.render_prompt()

        if action == "cancel":
            self._cancel_qr_task()
            await self._cleanup_qr_message()
            self.session = NumpadSession(stage="idle")
            return self.render_prompt()

        if action == "phone":
            self._cancel_qr_task()
            await self._cleanup_qr_message()
            s.stage = "phone"
            s.code = ""
            return self.render_prompt()

        if action == "qr":
            owner = s.owner_id or int(sender_id or 0)
            return await self._start_qr_flow(owner)

        if action == "clr":
            if s.stage == "phone":
                s.phone = ""
            elif s.stage == "code":
                s.code = ""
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
                    await self._finalize_authorized()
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
            await self._finalize_authorized()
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
