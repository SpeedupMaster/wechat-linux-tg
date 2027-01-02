"""Pairing guard, zero-plaintext Telegram numpad + QR login, and WeChat `/login` QR flow."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import logging
import random
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import segno
from telethon import Button
from telethon.errors import SessionPasswordNeededError

from .client import WeChatdClient, format_wechatd_unreachable_notice, is_wechatd_unreachable_error
from .store import Store

log = logging.getLogger(__name__)

NUMPAD_PREFIX = "tglogin:"
WX_AUTH_CALLBACK_PREFIX = "wxauth:"
AUTO_RELOGIN_LAST_TS_KEY = "auto_relogin_last_ts"
MAX_PAIRING_FAILURES = 10


def _fmt_zh_duration(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s} 秒"
    if s < 3600:
        m, rem = divmod(s, 60)
        return f"{m} 分 {rem} 秒" if rem else f"{m} 分钟"
    h, rem = divmod(s, 3600)
    m = rem // 60
    return f"{h} 小时 {m} 分钟" if m else f"{h} 小时"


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
        [Button.inline("📷 手机 Telegram 扫码登录（推荐）", f"{prefix}qr")],
        [Button.inline("🔢 数字键盘验证码登录", f"{prefix}phone")],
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


def build_password_buttons(*, prefix: str = NUMPAD_PREFIX) -> list[list[Any]]:
    return [[Button.inline("❌ 取消登录", f"{prefix}cancel")]]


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
    authorized_label: str = ""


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
        done_buttons_provider: Callable[[], list[list[Any]] | None] | None = None,
        owner_id_provider: Callable[[], int | None] | None = None,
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
        self.done_buttons_provider = done_buttons_provider
        self.owner_id_provider = owner_id_provider
        self.qr_wait_timeout = qr_wait_timeout
        self.qr_max_refreshes = qr_max_refreshes
        self._qr_task: asyncio.Task[Any] | None = None
        self.last_callback_deleted_source: bool = False

    @property
    def active(self) -> bool:
        return self.session.stage in ("method", "phone", "code", "qr", "password")

    def _cancel_qr_task(self) -> None:
        task, self._qr_task = self._qr_task, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _cleanup_qr_message(self) -> bool:
        qr_mid = self.session.qr_msg_id
        owner_id = self.session.owner_id
        self.session.qr_msg_id = None
        if qr_mid is not None and owner_id and self.bot is not None and hasattr(self.bot, "delete_messages"):
            with contextlib.suppress(Exception):
                await self.bot.delete_messages(owner_id, [qr_mid])
            return True
        return False

    async def _cleanup_prompt_message(self) -> bool:
        prompt_mid = self.session.prompt_msg_id
        owner_id = self.session.owner_id
        self.session.prompt_msg_id = None
        if prompt_mid is not None and owner_id and self.bot is not None and hasattr(self.bot, "delete_messages"):
            with contextlib.suppress(Exception):
                await self.bot.delete_messages(owner_id, [prompt_mid])
            return True
        return False

    async def stop(self) -> None:
        task, self._qr_task = self._qr_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def cancel_active(self) -> bool:
        """Cancel any active login stage (including QR or 2FA password prompt) and clean up prompts."""
        if not self.active:
            return False
        self._cancel_qr_task()
        await self._cleanup_qr_message()
        await self._cleanup_prompt_message()
        self.session = NumpadSession(stage="idle")
        return True

    async def _resolve_authorized_label(self) -> str:
        get_me = getattr(self.user, "get_me", None)
        if not callable(get_me):
            return ""
        try:
            me = await get_me()
        except Exception:
            return ""
        if me is None:
            return ""
        first = str(getattr(me, "first_name", "") or "").strip()
        last = str(getattr(me, "last_name", "") or "").strip()
        name = " ".join(p for p in (first, last) if p).strip()
        uname = str(getattr(me, "username", "") or "").strip().lstrip("@")
        if name and uname:
            return f"{name} (@{uname})"
        if name:
            return name
        if uname:
            return f"@{uname}"
        uid = getattr(me, "id", None)
        return f"ID {uid}" if uid else ""

    async def _finalize_authorized(self) -> bool:
        if callable(self.validate_authorized):
            err_msg = await self.validate_authorized()
            if err_msg:
                self.session.stage = "phone"
                self.session.phone = ""
                self.session.code = ""
                self.session.last_error = err_msg
                return False
        self.session.authorized_label = await self._resolve_authorized_label()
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
                "请使用对应账号的手机 Telegram：\n"
                "<b>设置 → 设备 → 关联桌面设备</b> 扫描上方二维码。\n"
                f"<i>二维码每 {int(self.qr_wait_timeout)} 秒自动刷新，也可点击下方按钮切换数字键盘。</i>{err}"
            )
            return text, build_qr_buttons(prefix=self.prefix)
        if s.stage == "password":
            text = (
                f"🛡️ <b>{self.account_title} 两步验证 (2FA)</b>\n"
                f"请直接发送两步验证密码（收到后将<b>立即删除</b>你的密码消息，发送 /cancel 或点击下方按钮可取消）：{err}"
            )
            return text, build_password_buttons(prefix=self.prefix)
        if s.stage == "done":
            who = f"（{s.authorized_label}）" if s.authorized_label else ""
            done_btns = self.done_buttons_provider() if callable(self.done_buttons_provider) else None
            return f"✅ <b>{self.account_title}登录成功！</b>{who}", done_btns
        return f"已取消 {self.account_title} 登录。", None

    async def start(self, owner_id: int, *, method: str = "phone") -> tuple[str, list[list[Any]] | None]:
        """Start Telegram user login flow (`method`: `'phone'` | `'qr'` | `'choose'`)."""
        self._cancel_qr_task()
        await self._cleanup_qr_message()
        await self._cleanup_prompt_message()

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
        await self._cleanup_prompt_message()
        qr_fn = getattr(self.user, "qr_login", None)
        if not callable(qr_fn):
            self.session.stage = "phone"
            self.session.owner_id = owner_id
            self.session.last_error = "当前客户端不支持扫码登录，请使用数字键盘输入手机号。"
            return self.render_prompt()

        try:
            if not self.user.is_connected():
                await self.user.connect()
            qr_login = await qr_fn()
        except Exception as exc:
            self.session.stage = "phone"
            self.session.owner_id = owner_id
            self.session.last_error = f"生成登录二维码失败：{exc}"
            return self.render_prompt()

        self.session.stage = "qr"
        self.session.owner_id = owner_id
        self.session.last_error = ""
        caption, buttons = self.render_prompt()

        if self.bot is not None:
            png_bytes = await asyncio.to_thread(render_qr_png, str(qr_login.url))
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
                await self._finalize_authorized()
                await self._cleanup_qr_message()
                if self.bot is not None:
                    out_text, out_btns = self.render_prompt()
                    await self.bot.send_message(
                        owner_id,
                        out_text,
                        buttons=out_btns,
                        parse_mode="html",
                    )
                return
            except SessionPasswordNeededError:
                self.session.stage = "password"
                self.session.last_error = ""
                await self._cleanup_qr_message()
                if self.bot is not None:
                    pw_text, pw_btns = self.render_prompt()
                    pw_msg = await self.bot.send_message(
                        owner_id, pw_text, buttons=pw_btns, parse_mode="html",
                    )
                    self.session.prompt_msg_id = getattr(pw_msg, "id", None)
                return
            except TimeoutError:
                refreshes += 1
                if refreshes > self.qr_max_refreshes or not callable(getattr(qr_login, "recreate", None)):
                    self.session.stage = "idle"
                    await self._cleanup_qr_message()
                    if self.bot is not None:
                        exp_msg = await self.bot.send_message(
                            owner_id,
                            f"⌛ {self.account_title} 登录二维码已过期，可点击下方按钮或发送 <code>{self.qr_retry_cmd}</code> 重新获取。",
                            buttons=build_method_buttons(prefix=self.prefix),
                            parse_mode="html",
                        )
                        self.session.prompt_msg_id = getattr(exp_msg, "id", None)
                    return
                try:
                    await qr_login.recreate()
                    await self._cleanup_qr_message()
                    if self.bot is not None:
                        caption, buttons = self.render_prompt()
                        qr_png = await asyncio.to_thread(render_qr_png, str(qr_login.url))
                        buf = io.BytesIO(qr_png)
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
                    msg = await self.bot.send_message(owner_id, txt, buttons=btns, parse_mode="html")
                    self.session.prompt_msg_id = getattr(msg, "id", None)
                return

    async def handle_callback(
        self, callback_data: str | bytes, *, sender_id: int | None = None
    ) -> tuple[str, list[list[Any]] | None]:
        self.last_callback_deleted_source = False
        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(self.prefix):
            return self.render_prompt()
        expected_owner = self.session.owner_id
        if not expected_owner and callable(self.owner_id_provider):
            expected_owner = int(self.owner_id_provider() or 0)
        if not expected_owner or sender_id is None or int(sender_id) != int(expected_owner):
            return "无权操作此登录会话。", None

        action = raw[len(self.prefix) :]
        s = self.session
        s.last_error = ""
        if not s.owner_id and sender_id:
            s.owner_id = int(sender_id)

        if action == "noop":
            return self.render_prompt()

        if action == "relogin":
            self._cancel_qr_task()
            if await self._cleanup_qr_message():
                self.last_callback_deleted_source = True
            s.stage = "method"
            s.phone = ""
            s.code = ""
            return self.render_prompt()

        if action == "cancel":
            self._cancel_qr_task()
            if await self._cleanup_qr_message():
                self.last_callback_deleted_source = True
            self.session = NumpadSession(stage="idle")
            return self.render_prompt()

        if action == "phone":
            self._cancel_qr_task()
            if await self._cleanup_qr_message():
                self.last_callback_deleted_source = True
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
            if await self._finalize_authorized():
                await self._cleanup_prompt_message()
        except Exception as exc:
            self.session.last_error = f"2FA 密码错误：{exc}"
        return self.render_prompt()


class WeChatLoginFlow:
    """Drives `/login` QR push, `auth.changed` notifications, and delayed one-shot `auto_relogin`."""

    def __init__(
        self,
        wechat: WeChatdClient,
        bot: Any,
        store: Store,
        *,
        config: Any | None = None,
    ) -> None:
        self.wechat = wechat
        self.bot = bot
        self.store = store
        self.config = config
        self.active_qr_message: tuple[int, int] | None = None
        self._active_qr_is_media: bool = False
        self._active_disconnect_message: tuple[int, int] | None = None
        self._transient_messages: list[tuple[int, int]] = []
        self._media_messages: set[tuple[int, int]] = set()
        self._last_online_notice: tuple[int, int, str] | None = None
        self._disconnect_alert_sent: bool = False

        # Optional per-instance overrides (otherwise read live from `self.config`)
        self.delay_min_sec: float | None = None
        self.delay_max_sec: float | None = None
        self.timeout_sec: float | None = None
        self.cooldown_sec: float | None = None
        self.poll_interval_sec: float = 2.0

        self._was_online: bool = bool(store.get("self_wxid"))
        self._last_state: str = ""
        self._auto_attempted: bool = False
        self._auto_phase: str = ""  # "" | "waiting" | "running"
        self._auto_task: asyncio.Task[Any] | None = None
        self._auto_cancel = asyncio.Event()
        self._online_event = asyncio.Event()
        self._login_lock = asyncio.Lock()

    @property
    def auto_relogin_enabled(self) -> bool:
        return bool(getattr(self.config, "auto_relogin", False))

    def _effective_delay_bounds(self) -> tuple[float, float]:
        low = (
            float(self.delay_min_sec)
            if self.delay_min_sec is not None
            else float(getattr(self.config, "auto_relogin_delay_min_sec", 45.0))
        )
        high = (
            float(self.delay_max_sec)
            if self.delay_max_sec is not None
            else float(getattr(self.config, "auto_relogin_delay_max_sec", 180.0))
        )
        low = max(0.0, low)
        high = max(low, high)
        return low, high

    def _effective_timeout_sec(self) -> float:
        val = (
            float(self.timeout_sec)
            if self.timeout_sec is not None
            else float(getattr(self.config, "auto_relogin_timeout_sec", 60.0))
        )
        return max(1.0, val)

    def _effective_cooldown_sec(self) -> float:
        val = (
            float(self.cooldown_sec)
            if self.cooldown_sec is not None
            else float(getattr(self.config, "auto_relogin_cooldown_sec", 3600.0))
        )
        return max(0.0, val)

    def _cooldown_remaining(self, *, now: float | None = None) -> float:
        cooldown = self._effective_cooldown_sec()
        if cooldown <= 0:
            return 0.0
        raw = self.store.get(AUTO_RELOGIN_LAST_TS_KEY)
        if not raw:
            return 0.0
        try:
            last_ts = float(raw)
        except ValueError:
            return 0.0
        ts = time.time() if now is None else float(now)
        return max(0.0, cooldown - max(0.0, ts - last_ts))

    def _record_auto_relogin_ts(self, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        self.store.set(AUTO_RELOGIN_LAST_TS_KEY, f"{ts:.3f}")

    @staticmethod
    def _manual_login_buttons() -> list[list[Any]]:
        return [[Button.inline("🔄 手动重新登录", f"{WX_AUTH_CALLBACK_PREFIX}manual")]]

    @staticmethod
    def _qr_action_buttons(
        *,
        retry_label: str = "🔄 刷新二维码",
        include_switch_qr: bool = False,
    ) -> list[list[Any]]:
        rows: list[list[Any]] = [
            [
                Button.inline(retry_label, f"{WX_AUTH_CALLBACK_PREFIX}manual"),
                Button.inline("🖥️ 查看完整桌面", f"{WX_AUTH_CALLBACK_PREFIX}screen"),
            ]
        ]
        if include_switch_qr:
            rows.append([Button.inline("🔀 切换账号扫码", f"{WX_AUTH_CALLBACK_PREFIX}switch_qr")])
        return rows

    @staticmethod
    def _waiting_auto_buttons() -> list[list[Any]]:
        return [
            [
                Button.inline("⚡ 立即手动登录", f"{WX_AUTH_CALLBACK_PREFIX}manual"),
                Button.inline("✖️ 取消本次自动重登", f"{WX_AUTH_CALLBACK_PREFIX}cancel_auto"),
            ]
        ]

    @staticmethod
    def _needs_qr_image(login_state: str, *, login_ui_kind: str = "", action: str = "") -> bool:
        if login_state != "qr_ready":
            return False
        if login_ui_kind == "relogin_prompt" or action == "relogin_prompt":
            return False
        return True

    def _track_transient_message(
        self,
        chat_id: int,
        msg_id: int | None,
        *,
        is_media: bool = False,
    ) -> tuple[int, int] | None:
        if msg_id is None:
            return None
        key = (int(chat_id), int(msg_id))
        if key not in self._transient_messages:
            self._transient_messages.append(key)
        if is_media:
            self._media_messages.add(key)
        return key

    async def _cleanup_transient_messages(self, *, keep: tuple[int, int] | None = None) -> None:
        targets: list[tuple[int, int]] = []
        for item in (*self._transient_messages, self.active_qr_message, self._active_disconnect_message):
            if item is not None and item != keep and item not in targets:
                targets.append(item)

        if keep is not None:
            self._transient_messages = [keep]
            self._media_messages = {keep} if keep in self._media_messages else set()
            if self.active_qr_message != keep:
                self.active_qr_message = None
                self._active_qr_is_media = False
            if self._active_disconnect_message != keep:
                self._active_disconnect_message = None
        else:
            self._transient_messages = []
            self._media_messages.clear()
            self.active_qr_message = None
            self._active_qr_is_media = False
            self._active_disconnect_message = None

        if not targets or self.bot is None or not hasattr(self.bot, "delete_messages"):
            return

        by_chat: dict[int, list[int]] = {}
        for cid, mid in targets:
            by_chat.setdefault(cid, []).append(mid)
        for cid, mids in by_chat.items():
            with contextlib.suppress(Exception):
                await self.bot.delete_messages(cid, mids)

    async def _cleanup_active_qr_message(self) -> None:
        prev = self.active_qr_message
        self.active_qr_message = None
        self._active_qr_is_media = False
        if prev is not None:
            self._transient_messages = [m for m in self._transient_messages if m != prev]
            self._media_messages.discard(prev)
            if self.bot is not None and hasattr(self.bot, "delete_messages"):
                chat_id, msg_id = prev
                with contextlib.suppress(Exception):
                    await self.bot.delete_messages(chat_id, [msg_id])

    async def _send_transient_text(
        self,
        chat_id: int,
        text: str,
        *,
        buttons: list[list[Any]] | None = None,
        clear_previous: bool = False,
        as_disconnect: bool = True,
    ) -> tuple[int, int] | None:
        if clear_previous:
            await self._cleanup_transient_messages()
        sent = await self.bot.send_message(chat_id, text, buttons=buttons, parse_mode="html")
        key = self._track_transient_message(chat_id, getattr(sent, "id", None), is_media=False)
        if as_disconnect and key is not None:
            self._active_disconnect_message = key
        return key

    async def _deliver_online_notice(
        self,
        owner: int,
        notice: str,
        *,
        who_key: str,
        was_already_online: bool = False,
    ) -> None:
        if was_already_online and self._last_online_notice is not None:
            prev_chat, prev_mid, prev_who = self._last_online_notice
            if prev_chat == int(owner):
                if who_key == prev_who or (who_key == "已登录" and prev_who not in ("", "已登录")):
                    return
                edit_fn = getattr(self.bot, "edit_message", None)
                if callable(edit_fn):
                    try:
                        await edit_fn(prev_chat, prev_mid, notice, buttons=None, parse_mode="html")
                        self._last_online_notice = (prev_chat, prev_mid, who_key)
                        return
                    except Exception:
                        log.debug("Failed to update online notice in place; sending fresh text", exc_info=True)
        sent = await self.bot.send_message(owner, notice, parse_mode="html")
        msg_id = getattr(sent, "id", None)
        if msg_id is not None:
            self._last_online_notice = (int(owner), int(msg_id), who_key)

    @staticmethod
    def _format_login_caption(
        login_state: str,
        *,
        action: str = "",
        message: str = "",
        login_ui_kind: str = "",
    ) -> str:
        if login_state == "qr_ready" and login_ui_kind == "relogin_prompt":
            return (
                "🔑 <b>微信处于快速登录界面</b>\n"
                "已尝试点击「登录」，当前界面尚未切换。\n"
                "若手机未收到登录确认，请点击下方「🔀 切换账号扫码」获取二维码，或查看桌面排查。"
            )
        if login_state == "qr_ready":
            return (
                "📱 <b>微信扫码登录</b>\n"
                "请使用手机微信扫描上方二维码。\n"
                "扫码并在手机确认后，本消息会自动更新为在线状态。"
            )
        if login_state == "confirm_wait":
            return (
                "📲 <b>请在手机微信确认登录</b>\n"
                "已触发登录请求，请在手机端点击「登录」。\n"
                "如手机未收到确认弹窗，可点击下方「🔀 切换账号扫码」改用二维码登录。"
            )
        if login_state == "security_verify":
            return (
                "🛡️ <b>微信触发安全验证</b>\n"
                "请点击下方「查看完整桌面」或发送 <code>/vnc</code> 通过浏览器完成验证。"
            )
        if login_state == "offline":
            return (
                "⏳ <b>微信客户端尚未就绪</b>\n"
                "微信可能正在启动中，请稍候几秒后点击「重新获取」重试，或查看桌面排障。"
            )
        extra = f"\n{message}" if message else ""
        return f"📱 <b>微信登录状态</b>：<code>{login_state}</code>{extra}"

    def _cancel_auto_task(self) -> None:
        self._auto_cancel.set()
        task, self._auto_task = self._auto_task, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        if self._auto_phase == "waiting":
            self._auto_phase = ""

    async def stop(self) -> None:
        self._auto_cancel.set()
        task, self._auto_task = self._auto_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._auto_phase = ""

    async def trigger_login(
        self,
        chat_id: int,
        *,
        force_qr: bool = False,
        source_msg: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Request login QR / one-click relogin from `wechatd` and push result to `chat_id`."""
        self._cancel_auto_task()
        try:
            async with self._login_lock:
                if force_qr:
                    res = await self.wechat.auth_login(allow_qr=True, force_qr=True)
                else:
                    res = await self.wechat.auth_login(allow_qr=True)
        except Exception as exc:
            if not is_wechatd_unreachable_error(exc):
                raise
            log.warning("wechatd unavailable during trigger_login: %s", exc)
            notice = format_wechatd_unreachable_notice(exc, short=False)
            buttons = self._qr_action_buttons(retry_label="🔄 重新获取", include_switch_qr=False)
            can_edit_source = (
                source_msg is not None
                and source_msg[0] == int(chat_id)
                and source_msg in self._transient_messages
                and source_msg not in self._media_messages
                and callable(getattr(self.bot, "edit_message", None))
            )
            if can_edit_source and source_msg is not None:
                with contextlib.suppress(Exception):
                    await self.bot.edit_message(
                        source_msg[0],
                        source_msg[1],
                        notice,
                        buttons=buttons,
                        parse_mode="html",
                    )
                    return {"ok": False, "login_state": "unreachable", "error": str(exc)}
            await self._send_transient_text(
                chat_id,
                notice,
                buttons=buttons,
                clear_previous=True,
                as_disconnect=False,
            )
            return {"ok": False, "login_state": "unreachable", "error": str(exc)}
        login_state = str(res.get("login_state") or "offline")
        login_ui_kind = str(res.get("login_ui_kind") or "")
        can_switch_account = bool(res.get("can_switch_account", False))
        action = str(res.get("action") or "")
        message = str(res.get("message") or "")
        img_b64 = str(res.get("image_png_b64") or "").strip()

        if login_state == "online":
            self._was_online = True
            self._last_state = "online"
            self._auto_attempted = False
            self._disconnect_alert_sent = False
            await self._cleanup_transient_messages()
            text = "✅ <b>微信已在线</b>，无需重复登录。"
            await self._deliver_online_notice(int(chat_id), text, who_key="已登录", was_already_online=False)
            return res

        caption = self._format_login_caption(
            login_state,
            action=action,
            message=message,
            login_ui_kind=login_ui_kind,
        )
        if login_state in ("offline", "security_verify"):
            retry_label = "🔄 重新获取"
        elif login_state == "confirm_wait" or login_ui_kind == "relogin_prompt":
            retry_label = "🔄 重新点击登录"
        else:
            retry_label = "🔄 刷新二维码"
        include_switch_qr = (
            login_state == "confirm_wait"
            or login_ui_kind == "relogin_prompt"
            or can_switch_account
        )
        buttons = self._qr_action_buttons(retry_label=retry_label, include_switch_qr=include_switch_qr)

        send_qr_photo = bool(img_b64) and self._needs_qr_image(
            login_state,
            login_ui_kind=login_ui_kind,
            action=action,
        )

        if send_qr_photo:
            await self._cleanup_transient_messages()
            png_bytes = base64.b64decode(img_b64)
            buf = io.BytesIO(png_bytes)
            buf.name = "wechat_login_qr.png"
            sent = await self.bot.send_file(chat_id, buf, caption=caption, buttons=buttons, parse_mode="html")
            key = self._track_transient_message(chat_id, getattr(sent, "id", None), is_media=True)
            self.active_qr_message = key
            self._active_qr_is_media = key is not None
            return res

        # Non-QR state (confirm_wait / relogin_prompt / offline / security_verify): text only, never send a photo.
        can_edit_source = (
            source_msg is not None
            and source_msg[0] == int(chat_id)
            and source_msg in self._transient_messages
            and source_msg not in self._media_messages
            and callable(getattr(self.bot, "edit_message", None))
        )
        if can_edit_source and source_msg is not None:
            await self._cleanup_transient_messages(keep=source_msg)
            try:
                await self.bot.edit_message(source_msg[0], source_msg[1], caption, buttons=buttons, parse_mode="html")
                self.active_qr_message = source_msg
                self._active_qr_is_media = False
                self._active_disconnect_message = None
                return res
            except Exception:
                log.debug("Failed to edit source login notice in place; sending fresh text", exc_info=True)

        await self._cleanup_transient_messages()
        sent = await self.bot.send_message(chat_id, caption, buttons=buttons, parse_mode="html")
        key = self._track_transient_message(chat_id, getattr(sent, "id", None), is_media=False)
        self.active_qr_message = key
        self._active_qr_is_media = False
        return res

    async def handle_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `wxauth:manual`, `wxauth:switch_qr`, `wxauth:screen`, and `wxauth:cancel_auto` inline buttons."""
        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(WX_AUTH_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        from .webapp.auth import is_strict_owner

        owner = self.store.owner
        if not is_strict_owner(owner, sender_id):
            return {"status": "forbidden", "toast": "⛔ 无权操作此登录按钮", "alert": True}

        action = raw[len(WX_AUTH_CALLBACK_PREFIX) :].strip()
        if action == "cancel_auto":
            self._auto_attempted = True
            self._cancel_auto_task()
            text = (
                "⏹️ <b>已取消本次微信自动重新登录</b>\n"
                "如需恢复在线，请点击下方按钮或发送 <code>/login</code> 手动登录。"
            )
            edit_fn = getattr(self.bot, "edit_message", None)
            if callable(edit_fn):
                with contextlib.suppress(Exception):
                    await edit_fn(chat_id, msg_id, text, buttons=self._manual_login_buttons(), parse_mode="html")
                    key = self._track_transient_message(chat_id, msg_id, is_media=False)
                    if key is not None:
                        self._active_disconnect_message = key
                    return {"status": "cancelled", "toast": "已取消本次自动重新登录"}
            await self._send_transient_text(
                chat_id,
                text,
                buttons=self._manual_login_buttons(),
                clear_previous=True,
                as_disconnect=True,
            )
            return {"status": "cancelled", "toast": "已取消本次自动重新登录"}

        if action == "manual":
            self._auto_attempted = True
            self._cancel_auto_task()
            target_chat = int(owner or chat_id)
            res = await self.trigger_login(target_chat, source_msg=(int(chat_id), int(msg_id)))
            if str(res.get("login_state") or "") == "unreachable":
                return {
                    "status": "wechatd_unavailable",
                    "toast": format_wechatd_unreachable_notice(short=True),
                    "alert": True,
                }
            return {"status": "manual_triggered", "toast": "🔄 已触发微信登录"}

        if action == "switch_qr":
            self._auto_attempted = True
            self._cancel_auto_task()
            target_chat = int(owner or chat_id)
            res = await self.trigger_login(target_chat, force_qr=True, source_msg=(int(chat_id), int(msg_id)))
            if str(res.get("login_state") or "") == "unreachable":
                return {
                    "status": "wechatd_unavailable",
                    "toast": format_wechatd_unreachable_notice(short=True),
                    "alert": True,
                }
            return {"status": "switch_qr_triggered", "toast": "🔀 正在切换账号并获取二维码"}

        if action == "screen":
            target_chat = int(owner or chat_id)
            try:
                png_bytes = await self.wechat.auth_screen()
            except Exception as exc:
                if not is_wechatd_unreachable_error(exc):
                    raise
                log.warning("wechatd unavailable during auth_screen callback: %s", exc)
                return {
                    "status": "wechatd_unavailable",
                    "toast": format_wechatd_unreachable_notice(exc, short=True),
                    "alert": True,
                }
            buf = io.BytesIO(png_bytes)
            buf.name = "wechat_screen.png"
            sent = await self.bot.send_file(
                target_chat,
                buf,
                caption="🖥️ 当前 Linux 微信虚拟桌面截图",
                buttons=self._qr_action_buttons(),
                parse_mode="html",
            )
            self._track_transient_message(target_chat, getattr(sent, "id", None), is_media=True)
            return {"status": "screen_sent", "toast": "🖥️ 已发送桌面截图"}

        return {"status": "unknown", "toast": ""}

    async def on_auth_changed(self, data: dict[str, Any]) -> None:
        """React to `auth.changed` SSE events from `wechatd`."""
        login_state = str(data.get("login_state") or "").strip()
        logout_reason = str(data.get("logout_reason") or "").strip().lower()
        wxid = str(data.get("wxid") or "").strip()
        nickname = str(data.get("nickname") or "").strip()
        if wxid:
            self.store.set("self_wxid", wxid)

        if login_state == "online":
            was_running_auto = self._auto_phase == "running"
            was_already_online = self._last_state == "online"
            self._was_online = True
            self._last_state = "online"
            self._auto_attempted = False
            self._disconnect_alert_sent = False
            self._online_event.set()
            if self._auto_phase == "waiting":
                self._cancel_auto_task()

            # Clean up all disconnect-to-login notices (alerts, QR photo, confirm prompt, screen shots)
            # so login success is always a single clean text-only message with no leftover images.
            await self._cleanup_transient_messages()

            who = f"{nickname} ({wxid})" if nickname and wxid else (nickname or wxid or "已登录")
            notice = f"✅ <b>微信登录成功</b>：{who}"
            if not was_running_auto:
                owner = self.store.owner
                if owner:
                    await self._deliver_online_notice(
                        int(owner),
                        notice,
                        who_key=who,
                        was_already_online=was_already_online,
                    )
            return

        self._online_event.clear()
        self._last_online_notice = None
        owner = self.store.owner

        if login_state == "confirm_wait":
            self._last_state = login_state
            confirm_text = "📲 <b>请在手机微信上点击确认登录…</b>"
            confirm_buttons = self._qr_action_buttons(retry_label="🔄 重新点击登录", include_switch_qr=True)
            if self.active_qr_message is not None:
                if self._active_qr_is_media:
                    chat_id = self.active_qr_message[0]
                    await self._cleanup_transient_messages()
                    sent = await self.bot.send_message(chat_id, confirm_text, buttons=confirm_buttons, parse_mode="html")
                    key = self._track_transient_message(chat_id, getattr(sent, "id", None), is_media=False)
                    self.active_qr_message = key
                    self._active_qr_is_media = False
                else:
                    chat_id, msg_id = self.active_qr_message
                    with contextlib.suppress(Exception):
                        await self.bot.edit_message(
                            chat_id,
                            msg_id,
                            confirm_text,
                            buttons=confirm_buttons,
                            parse_mode="html",
                        )
            elif self._active_disconnect_message is not None:
                chat_id, msg_id = self._active_disconnect_message
                edit_fn = getattr(self.bot, "edit_message", None)
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, confirm_text, buttons=confirm_buttons, parse_mode="html")
                        self.active_qr_message = (chat_id, msg_id)
                        self._active_qr_is_media = False
                        self._active_disconnect_message = None
            return

        if login_state == "security_verify":
            self._last_state = login_state
            self._auto_attempted = True
            self._disconnect_alert_sent = False
            self._cancel_auto_task()
            if owner:
                await self._send_transient_text(
                    int(owner),
                    "⚠️ <b>微信触发安全验证</b>：<code>security_verify</code>\n"
                    "已停止自动重登，请点击下方「查看完整桌面」或通过 <code>/vnc</code> 查看桌面弹窗。",
                    buttons=self._qr_action_buttons(retry_label="🔄 重新获取"),
                    clear_previous=True,
                    as_disconnect=True,
                )
            return

        if login_state not in ("qr_ready", "offline"):
            self._last_state = login_state
            return

        self._last_state = login_state

        # 1. Kicked by another computer/device -> NEVER auto-relogin so we don't kick the other device offline!
        if logout_reason == "kicked":
            self._auto_attempted = True
            self._disconnect_alert_sent = False
            self._cancel_auto_task()
            if owner:
                extra = "为避免把另一台设备顶下线，本次<b>不会自动重新登录</b>；" if self.auto_relogin_enabled else ""
                await self._send_transient_text(
                    int(owner),
                    "⚠️ <b>微信已在另一台设备登录</b>\n"
                    f"{extra}如需切回本服务，请点击下方按钮或发送 <code>/login</code> 手动登录。",
                    buttons=self._manual_login_buttons(),
                    clear_previous=True,
                    as_disconnect=True,
                )
            return

        # 2. If auto_relogin is disabled (or WeChat has never logged in on this bridge yet), keep standard manual prompt
        has_account = self._was_online or bool(self.store.get("self_wxid"))
        if not self.auto_relogin_enabled or not has_account:
            # Before first login completes, avoid spamming redundant `qr_ready` alerts while user is already onboarding.
            if not has_account and (self.active_qr_message is not None or login_state == "qr_ready"):
                return
            # While the user already has an active login/QR prompt displayed, suppress redundant `qr_ready` alerts.
            if self.active_qr_message is not None and login_state == "qr_ready":
                return
            if owner and login_state in ("offline", "qr_ready"):
                hint = (
                    "微信客户端正在启动或未就绪，请稍候或点击下方按钮重试。"
                    if login_state == "offline"
                    else "请点击下方按钮重新登录，或切换账号扫码。"
                )
                text = f"⚠️ <b>微信已断开连接</b>（<code>{login_state}</code>）\n{hint}"
                buttons = self._qr_action_buttons(
                    retry_label="🔄 重新登录微信",
                    include_switch_qr=(login_state == "qr_ready"),
                )
                if self._active_disconnect_message is not None:
                    alert_chat, alert_mid = self._active_disconnect_message
                    edit_fn = getattr(self.bot, "edit_message", None)
                    if callable(edit_fn):
                        with contextlib.suppress(Exception):
                            await edit_fn(alert_chat, alert_mid, text, buttons=buttons, parse_mode="html")
                    return
                if self._disconnect_alert_sent:
                    return
                await self._send_transient_text(
                    int(owner),
                    text,
                    buttons=buttons,
                    clear_previous=False,
                    as_disconnect=True,
                )
                self._disconnect_alert_sent = True
            return

        # 3. Auto-relogin already waiting/running or already attempted in this sign-out episode
        if self._auto_phase in ("waiting", "running"):
            return
        if self._auto_attempted:
            if owner:
                await self._send_transient_text(
                    int(owner),
                    "⚠️ <b>微信已退出登录</b>：本次掉线已尝试过自动登录，请点击下方按钮或发送 <code>/login</code> 手动登录。",
                    buttons=self._manual_login_buttons(),
                    clear_previous=True,
                    as_disconnect=True,
                )
            return

        # 4. Persistent cooldown guard across restarts
        rem = self._cooldown_remaining()
        if rem > 0:
            self._auto_attempted = True
            cooldown = self._effective_cooldown_sec()
            if owner:
                await self._send_transient_text(
                    int(owner),
                    f"⚠️ <b>微信已退出登录</b>：距离上次自动重登不足 {_fmt_zh_duration(cooldown)}"
                    f"（冷却剩余约 {_fmt_zh_duration(rem)}），为避免触发风控，本次不会自动登录。\n"
                    "请点击下方按钮或发送 <code>/login</code> 手动登录。",
                    buttons=self._manual_login_buttons(),
                    clear_previous=True,
                    as_disconnect=True,
                )
            return

        # 5. Schedule single delayed auto-relogin with randomized human-like jitter
        self._auto_attempted = True
        low, high = self._effective_delay_bounds()
        delay = random.uniform(low, high) if high > low else low
        self._auto_cancel.clear()
        self._auto_phase = "waiting"
        self._auto_task = asyncio.create_task(self._run_auto_relogin(delay))

        if owner:
            when = f"约 {_fmt_zh_duration(delay)}后" if delay >= 1.0 else "稍后"
            await self._send_transient_text(
                int(owner),
                f"⚠️ <b>微信已退出登录</b>，将在{when}自动尝试重新登录一次"
                "（需手机微信已开启「自动登录该设备」；失败则不再自动重试）。\n"
                "你也可以点击下方按钮立即手动登录，或取消本次自动重登。",
                buttons=self._waiting_auto_buttons(),
                clear_previous=True,
                as_disconnect=True,
            )

    async def _finish_auto_relogin_online(self, owner: int | None) -> None:
        self._was_online = True
        self._last_state = "online"
        self._auto_attempted = False
        self._disconnect_alert_sent = False
        await self._cleanup_transient_messages()
        if owner:
            await self._deliver_online_notice(
                int(owner),
                "✅ 微信掉线后已自动重新登录并恢复在线。",
                who_key="已登录",
                was_already_online=False,
            )

    async def _run_auto_relogin(self, delay: float) -> None:
        """Wait randomized delay, verify signed-out state, click '进入微信' once, and await online confirmation."""
        owner = self.store.owner
        try:
            if delay > 0:
                try:
                    await asyncio.wait_for(self._auto_cancel.wait(), timeout=delay)
                    return
                except TimeoutError:
                    pass

            if self._auto_cancel.is_set() or self._last_state == "online":
                return
            if self._login_lock.locked():
                return

            async with self._login_lock:
                if self._auto_cancel.is_set() or self._last_state == "online":
                    return
                self._auto_phase = "running"
                self._record_auto_relogin_ts()
                res = await self.wechat.auth_login(allow_qr=False)

            action = str(res.get("action") or "")
            st = str(res.get("login_state") or "")
            if st == "online" or action == "already_online":
                await self._finish_auto_relogin_online(owner)
                return

            if action == "kicked":
                if owner:
                    await self._send_transient_text(
                        int(owner),
                        "⚠️ 微信自动登录已跳过（检测到账号在另一台设备登录），不再自动重试。",
                        buttons=self._manual_login_buttons(),
                        clear_previous=True,
                        as_disconnect=True,
                    )
                return

            if action == "qr_required":
                if owner:
                    await self._send_transient_text(
                        int(owner),
                        "⚠️ 微信自动登录未完成（当前需要扫码登录，无法自动完成），不再自动重试。\n"
                        "请点击下方按钮或发送 <code>/login</code> 手动扫码登录。",
                        buttons=self._manual_login_buttons(),
                        clear_previous=True,
                        as_disconnect=True,
                    )
                return

            if action == "offline" or st == "offline":
                if owner:
                    await self._send_transient_text(
                        int(owner),
                        "⚠️ 微信自动登录未完成（微信进程当前未就绪），不再自动重试。\n"
                        "请稍后点击下方按钮或发送 <code>/status</code> 检查状态。",
                        buttons=self._manual_login_buttons(),
                        clear_previous=True,
                        as_disconnect=True,
                    )
                return

            if st == "security_verify":
                if owner:
                    await self._send_transient_text(
                        int(owner),
                        "⚠️ 微信自动登录遇到安全验证弹窗，不再自动重试。请发送 <code>/screen</code> 或通过 <code>/vnc</code> 处理。",
                        buttons=self._manual_login_buttons(),
                        clear_previous=True,
                        as_disconnect=True,
                    )
                return

            # Wait up to `timeout_sec` for WeChat to reach `online` (via SSE `_online_event` or `/v1/status` poll)
            deadline = time.monotonic() + self._effective_timeout_sec()
            poll = max(0.02, float(self.poll_interval_sec))
            while time.monotonic() < deadline:
                if self._auto_cancel.is_set():
                    return
                if self._online_event.is_set() or self._last_state == "online":
                    await self._finish_auto_relogin_online(owner)
                    return
                rem_wait = max(0.01, min(poll, deadline - time.monotonic()))
                try:
                    await asyncio.wait_for(self._online_event.wait(), timeout=rem_wait)
                    if self._online_event.is_set():
                        await self._finish_auto_relogin_online(owner)
                        return
                except TimeoutError:
                    pass
                if self._auto_cancel.is_set():
                    return
                try:
                    snap = await self.wechat.status()
                except Exception:
                    continue
                snap_state = str(snap.get("login_state") or "")
                if snap_state == "online":
                    wxid = str(snap.get("wxid") or "").strip()
                    if wxid:
                        self.store.set("self_wxid", wxid)
                    await self._finish_auto_relogin_online(owner)
                    return
                if snap_state == "security_verify":
                    if owner:
                        await self._send_transient_text(
                            int(owner),
                            "⚠️ 微信自动登录遇到安全验证弹窗，不再自动重试。请发送 <code>/screen</code> 查看。",
                            buttons=self._manual_login_buttons(),
                            clear_previous=True,
                            as_disconnect=True,
                        )
                    return

            if owner and not self._auto_cancel.is_set():
                await self._send_transient_text(
                    int(owner),
                    "⚠️ 微信自动登录超时（可能需要在手机微信开启「自动登录该设备」或手动点击确认），不再自动重试。\n"
                    "请点击下方按钮或发送 <code>/login</code> 手动登录。",
                    buttons=self._manual_login_buttons(),
                    clear_previous=True,
                    as_disconnect=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Auto-relogin failed: %s", exc, exc_info=True)
            if owner and not self._auto_cancel.is_set():
                await self._send_transient_text(
                    int(owner),
                    f"⚠️ 微信自动登录失败（<code>{exc}</code>），不再自动重试。请点击下方按钮手动登录。",
                    buttons=self._manual_login_buttons(),
                    clear_previous=True,
                    as_disconnect=True,
                )
        finally:
            self._auto_phase = ""
            if self._auto_task is asyncio.current_task():
                self._auto_task = None
