"""AT-SPI2 accessibility tree inspection and lightweight Pillow modal template fallback.

PyGObject (gi.repository.Atspi) is lazily imported inside LinuxAtspiBackend so all
pure tree analysis and tests run cleanly on Windows/macOS CI without GTK/AT-SPI installed.
"""

from __future__ import annotations

import io
import logging
import re
import threading
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from PIL import Image, ImageChops

logger = logging.getLogger(__name__)

# Trailing group member count suffix: "项目群 (28)", "测试群(12)", "项目群（28）"
_GROUP_COUNT_RE = re.compile(r"\s*[\(（]\s*\d+\s*[\)）]\s*$")

_SECURITY_KEYWORDS: tuple[str, ...] = (
    "安全验证",
    "滑块",
    "拼图",
    "验证登录",
    "验证码",
    "登录环境异常",
    "security verification",
    "verify your identity",
)

_CONFIRM_WAIT_KEYWORDS: tuple[str, ...] = (
    "请在手机上确认",
    "手机确认登录",
    "手机确认",
    "扫描成功",
    "已扫码",
    "正在登录",
    "登录中",
    "confirm on phone",
    "confirm login",
    "scan successful",
)

_QR_LOGIN_KEYWORDS: tuple[str, ...] = (
    "扫码登录",
    "二维码",
    "进入微信",
    "切换账号",
    "刷新二维码",
    "微信登录",
    "重新登录",
    "log in",
    "enter wechat",
    "switch account",
    "scan qr",
    "qr code",
)

_RELOGIN_BUTTON_LABELS: tuple[str, ...] = (
    "进入微信",
    "登录",
    "重新登录",
    "enter wechat",
    "log in",
    "login",
)

_SWITCH_ACCOUNT_LABELS: tuple[str, ...] = (
    "切换账号",
    "switch account",
)

_KICKED_LOGOUT_KEYWORDS: tuple[str, ...] = (
    "另一台电脑",
    "另一台设备",
    "其他设备登录",
    "其他电脑登录",
    "已在别处登录",
    "在别处登录",
    "logged in on another",
    "another device",
    "another computer",
)

_SIGNED_OUT_KEYWORDS: tuple[str, ...] = (
    "已退出微信",
    "已在手机上退出",
    "已退出登录",
    "你的微信已退出",
    "登录已过期",
    "登录状态已失效",
    "signed out",
    "logged out",
    "session expired",
)

_LOGOUT_DISMISS_LABELS: frozenset[str] = frozenset(
    {
        "确定",
        "我知道了",
        "知道了",
        "好",
        "好的",
        "ok",
        "got it",
    }
)

_HEADER_IGNORE_LABELS: frozenset[str] = frozenset(
    {
        "最小化",
        "最大化",
        "还原",
        "关闭",
        "置顶",
        "取消置顶",
        "聊天信息",
        "更多",
        "...",
        "···",
        "语音聊天",
        "视频聊天",
        "语音通话",
        "视频通话",
        "搜索聊天记录",
        "minimize",
        "maximize",
        "restore",
        "close",
        "pin",
        "unpin",
        "voice call",
        "video call",
        "search chat history",
        "chat info",
        "more",
    }
)

_SEARCH_SECTION_HEADERS: frozenset[str] = frozenset(
    {
        "联系人",
        "群聊",
        "聊天记录",
        "公众号",
        "功能",
        "更多",
        "最近使用",
        "contacts",
        "group chats",
        "chat history",
        "official accounts",
        "more",
    }
)

_INPUT_ROLES: frozenset[str] = frozenset(
    {
        "text",
        "entry",
        "document text",
        "document web",
        "paragraph",
        "rich text",
        "combo box",
    }
)

_CLICKABLE_ITEM_ROLES: frozenset[str] = frozenset(
    {
        "list item",
        "menu item",
        "table cell",
        "tree item",
        "push button",
        "panel",
        "label",
    }
)


@dataclass
class AtspiNode:
    """Inspectable snapshot of an AT-SPI2 accessible node."""

    role: str
    name: str = ""
    text: str = ""
    states: frozenset[str] = field(default_factory=frozenset)
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    actions: list[str] = field(default_factory=list)
    children: list[AtspiNode] = field(default_factory=list)
    _native: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.states, frozenset):
            self.states = frozenset(str(s).lower() for s in self.states)
        else:
            self.states = frozenset(str(s).lower() for s in self.states)
        self.role = self.role.strip().lower()

    @property
    def x(self) -> int:
        return self.bounds[0]

    @property
    def y(self) -> int:
        return self.bounds[1]

    @property
    def width(self) -> int:
        return self.bounds[2]

    @property
    def height(self) -> int:
        return self.bounds[3]

    @property
    def right(self) -> int:
        return self.bounds[0] + self.bounds[2]

    @property
    def bottom(self) -> int:
        return self.bounds[1] + self.bounds[3]

    @property
    def area(self) -> int:
        return max(0, self.width) * max(0, self.height)

    @property
    def has_bounds(self) -> bool:
        return self.width > 0 and self.height > 0

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + self.width // 2, self.y + self.height // 2)

    @property
    def display_text(self) -> str:
        return (self.text or self.name).strip()

    @property
    def is_visible(self) -> bool:
        if not self.states:
            return True
        if "invisible" in self.states or "defunct" in self.states:
            return False
        if "showing" in self.states or "visible" in self.states:
            return True
        return True

    def iter_descendants(self, *, include_self: bool = True) -> Iterator[AtspiNode]:
        if include_self:
            yield self
        for child in self.children:
            yield from child.iter_descendants(include_self=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "name": self.name,
            "text": self.text,
            "states": sorted(self.states),
            "bounds": list(self.bounds),
            "actions": list(self.actions),
            "children": [c.to_dict() for c in self.children],
        }


@runtime_checkable
class AtspiBackend(Protocol):
    """Interface for fetching and invoking actions on the WeChat AT-SPI2 tree."""

    def get_wechat_root(self) -> AtspiNode | None:
        """Return the root AtspiNode for the WeChat application, or None if unavailable."""
        ...

    def click_node(self, node: AtspiNode) -> bool:
        """Invoke a native AT-SPI click/press action if available; return True on success."""
        ...


_MAIN_CHAT_WINDOW_NAMES: frozenset[str] = frozenset({"微信", "wechat", "weixin"})
_NON_VOIP_WINDOW_NAMES: frozenset[str] = frozenset({"朋友圈", "moments"})
_VOIP_TOP_WINDOW_NAME_HINTS: tuple[str, ...] = (
    "voip",
    "语音通话",
    "视频通话",
    "通话窗口",
    "来电",
    "voice call",
    "video call",
    "通话",
)


class LinuxAtspiBackend:
    """Real Linux AT-SPI2 backend backed by PyGObject (gi.repository.Atspi)."""

    def __init__(self, *, max_depth: int = 24, max_nodes: int = 4000) -> None:
        self._max_depth = max_depth
        self._max_nodes = max_nodes
        self._atspi: Any = None
        self._lock = threading.Lock()

    def _ensure_atspi(self) -> Any:
        if self._atspi is not None:
            return self._atspi
        import gi  # type: ignore[import-not-found]

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi  # type: ignore[import-not-found]

        self._atspi = Atspi
        return Atspi

    def _find_wechat_app(self, atspi: Any) -> Any | None:
        desktop = atspi.get_desktop(0)
        if desktop is None:
            return None
        count = desktop.get_child_count()
        for idx in range(count):
            app = desktop.get_child_at_index(idx)
            if app is None:
                continue
            app_name = (app.get_name() or "").strip().lower()
            if any(tok in app_name for tok in ("wechat", "weixin", "微信")):
                return app
        return None

    def get_wechat_root(self) -> AtspiNode | None:
        with self._lock:
            try:
                atspi = self._ensure_atspi()
            except Exception as exc:
                logger.debug("AT-SPI2 unavailable: %s", exc)
                return None

            try:
                app = self._find_wechat_app(atspi)
                if app is None:
                    return None
                budget = [self._max_nodes]
                return self._snapshot(app, atspi, depth=0, budget=budget)
            except Exception:
                logger.exception("Failed reading AT-SPI2 desktop tree")
            return None

    def get_voip_window_root(self, *, max_depth: int = 12, max_nodes: int = 250) -> AtspiNode | None:
        """Shallowly inspect WeChat top-level (`depth=1`) windows and snapshot only VoIP candidates.

        Avoids traversing the ~4000-node main chat workspace during frequent VoIP polling while
        preserving Pass 1/2/3 detection and chat-history-bubble false-positive guards in
        `inspect_voip_window(...)`.
        """
        with self._lock:
            try:
                atspi = self._ensure_atspi()
            except Exception as exc:
                logger.debug("AT-SPI2 unavailable: %s", exc)
                return None

            try:
                app = self._find_wechat_app(atspi)
                if app is None:
                    return None

                app_role, app_name, _, app_states, app_bounds, _ = self._read_accessible_meta(
                    app,
                    atspi,
                    include_text_and_actions=False,
                )

                has_main_window = False
                has_main_workspace_input = False
                visible_child_count = 0
                candidate_windows: list[tuple[int, Any, str]] = []
                main_window_candidates: list[tuple[int, int, Any, str]] = []
                shallow_input_stubs: list[AtspiNode] = []

                child_count = app.get_child_count()
                for i in range(child_count):
                    child_acc = app.get_child_at_index(i)
                    if child_acc is None:
                        continue
                    c_role, c_name, _, c_states, c_bounds, _ = self._read_accessible_meta(
                        child_acc,
                        atspi,
                        include_text_and_actions=False,
                    )
                    if "invisible" in c_states or "defunct" in c_states:
                        continue
                    visible_child_count += 1
                    c_name_l = c_name.strip().lower()
                    c_has_bounds = c_bounds[2] > 0 and c_bounds[3] > 0

                    if c_role in {"frame", "window"}:
                        if c_name_l in _NON_VOIP_WINDOW_NAMES:
                            continue
                        if c_name_l in _MAIN_CHAT_WINDOW_NAMES and (
                            not c_has_bounds or (c_bounds[2] >= 650 and c_bounds[3] >= 480)
                        ):
                            area = (c_bounds[2] * c_bounds[3]) if c_has_bounds else 0
                            main_window_candidates.append((area, i, child_acc, c_role))
                            continue
                        prio = 0 if any(k in c_name_l for k in _VOIP_TOP_WINDOW_NAME_HINTS) else 2
                        candidate_windows.append((prio, child_acc, c_role))
                    elif c_role in {"dialog", "alert"}:
                        prio = 0 if any(k in c_name_l for k in _VOIP_TOP_WINDOW_NAME_HINTS) else 1
                        candidate_windows.append((prio, child_acc, c_role))
                    elif c_role == "panel":
                        if any(k in c_name_l for k in _VOIP_TOP_WINDOW_NAME_HINTS):
                            candidate_windows.append((3, child_acc, c_role))
                    elif c_role in _INPUT_ROLES or "editable" in c_states:
                        has_main_workspace_input = True
                        shallow_input_stubs.append(
                            AtspiNode(
                                role=c_role,
                                name=c_name,
                                states=c_states,
                                bounds=c_bounds,
                                _native=child_acc,
                            )
                        )

                if main_window_candidates:
                    has_main_window = True
                    # Skip at most one main chat workspace (the largest-area frame; break ties by first index)
                    # so secondary landscape VoIP windows that inherit Qt's default "微信"/"WeChat" title
                    # are still inspected.
                    main_idx = max(
                        range(len(main_window_candidates)),
                        key=lambda idx: (main_window_candidates[idx][0], -main_window_candidates[idx][1]),
                    )
                    for idx, (_, _, m_acc, m_role) in enumerate(main_window_candidates):
                        if idx != main_idx:
                            candidate_windows.append((2, m_acc, m_role))

                if candidate_windows:
                    candidate_windows.sort(key=lambda item: item[0])
                    budget = [max(1, int(max_nodes))]
                    snapped_children: list[AtspiNode] = list(shallow_input_stubs)
                    for _, cand_acc, cand_role in candidate_windows:
                        if budget[0] <= 0:
                            break
                        node = self._snapshot(
                            cand_acc,
                            atspi,
                            depth=0,
                            budget=budget,
                            max_depth=max_depth,
                        )
                        if cand_role == "panel" and not _has_voip_control_button(node):
                            continue
                        snapped_children.append(node)
                    if len(snapped_children) == len(shallow_input_stubs):
                        return None
                    return AtspiNode(
                        role=app_role,
                        name=app_name,
                        states=app_states,
                        bounds=app_bounds,
                        children=snapped_children,
                        _native=app,
                    )

                if has_main_window or has_main_workspace_input or visible_child_count == 0:
                    return None

                # Standalone VoIP root (no main chat window / search / composer widgets present)
                budget = [max(1, int(max_nodes))]
                return self._snapshot(app, atspi, depth=0, budget=budget, max_depth=max_depth)
            except Exception:
                logger.exception("Failed reading shallow AT-SPI2 VoIP window tree")
            return None

    def _read_accessible_meta(
        self,
        acc: Any,
        atspi: Any,
        *,
        include_text_and_actions: bool = True,
    ) -> tuple[str, str, str, frozenset[str], tuple[int, int, int, int], list[str]]:
        role = ""
        name = ""
        text = ""
        states: set[str] = set()
        bounds = (0, 0, 0, 0)
        actions: list[str] = []

        try:
            role = (acc.get_role_name() or "").strip().lower()
        except Exception:
            role = ""
        try:
            name = acc.get_name() or ""
        except Exception:
            name = ""
        if include_text_and_actions:
            try:
                text_iface = acc.get_text_iface()
                if text_iface is not None:
                    char_count = text_iface.get_character_count()
                    if char_count > 0:
                        text = text_iface.get_text(0, min(char_count, 512)) or ""
            except Exception:
                text = ""
        try:
            state_set = acc.get_state_set()
            if state_set is not None:
                for st in state_set.get_states():
                    st_name = atspi.state_get_name(st)
                    if st_name:
                        states.add(st_name.lower())
        except Exception:
            pass
        try:
            comp = acc.get_component_iface()
            if comp is not None:
                ext = comp.get_extents(atspi.CoordType.SCREEN)
                bounds = (int(ext.x), int(ext.y), int(ext.width), int(ext.height))
        except Exception:
            pass
        if include_text_and_actions:
            try:
                act = acc.get_action_iface()
                if act is not None:
                    n_actions = act.get_n_actions()
                    for i in range(n_actions):
                        aname = act.get_action_name(i)
                        if aname:
                            actions.append(aname.lower())
            except Exception:
                pass

        return role, name, text, frozenset(states), bounds, actions

    def _snapshot(
        self,
        acc: Any,
        atspi: Any,
        *,
        depth: int,
        budget: list[int],
        max_depth: int | None = None,
    ) -> AtspiNode:
        budget[0] -= 1
        role, name, text, states, bounds, actions = self._read_accessible_meta(
            acc,
            atspi,
            include_text_and_actions=True,
        )

        limit_depth = self._max_depth if max_depth is None else max_depth
        children: list[AtspiNode] = []
        if depth < limit_depth and budget[0] > 0:
            try:
                child_count = acc.get_child_count()
                for i in range(child_count):
                    if budget[0] <= 0:
                        break
                    child_acc = acc.get_child_at_index(i)
                    if child_acc is not None:
                        children.append(
                            self._snapshot(
                                child_acc,
                                atspi,
                                depth=depth + 1,
                                budget=budget,
                                max_depth=max_depth,
                            )
                        )
            except Exception:
                pass

        return AtspiNode(
            role=role,
            name=name,
            text=text,
            states=states,
            bounds=bounds,
            actions=actions,
            children=children,
            _native=acc,
        )

    def click_node(self, node: AtspiNode) -> bool:
        native = node._native
        if native is None:
            return False
        with self._lock:
            try:
                act = native.get_action_iface()
                if act is None:
                    return False
                n_actions = act.get_n_actions()
                for preferred in ("click", "press", "activate", "select"):
                    for i in range(n_actions):
                        if (act.get_action_name(i) or "").lower() == preferred:
                            return bool(act.do_action(i))
                if n_actions > 0:
                    return bool(act.do_action(0))
            except Exception:
                logger.debug("AT-SPI native action failed for node %r", node.display_text, exc_info=True)
            return False


def normalize_chat_title(raw_title: str) -> str:
    """Strip surrounding whitespace and trailing group member counts like '项目群 (28)'."""
    cleaned = raw_title.strip()
    return _GROUP_COUNT_RE.sub("", cleaned).strip()


def titles_match(actual_title: str | None, expected_titles: Sequence[str]) -> bool:
    """Compare the active chat top-bar title against expected contact/group titles.

    Supports both exact matches ('测试群 (12)') and normalized matches ('测试群').
    """
    if not actual_title or not actual_title.strip():
        return False
    actual_clean = actual_title.strip()
    actual_norm = normalize_chat_title(actual_clean)
    for exp in expected_titles:
        if not exp or not exp.strip():
            continue
        exp_clean = exp.strip()
        exp_norm = normalize_chat_title(exp_clean)
        if actual_clean == exp_clean:
            return True
        if actual_norm and exp_norm and actual_norm == exp_norm:
            return True
    return False


def _collect_visible_texts(root: AtspiNode) -> list[str]:
    texts: list[str] = []
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.name.strip():
            texts.append(node.name.strip())
        if node.text.strip() and node.text.strip() != node.name.strip():
            texts.append(node.text.strip())
    return texts


def _contains_any(texts: Iterable[str], keywords: Sequence[str]) -> bool:
    lowered = [t.lower() for t in texts]
    for kw in keywords:
        kw_l = kw.lower()
        if any(kw_l in t for t in lowered):
            return True
    return False


def detect_logout_reason(root: AtspiNode | None) -> str:
    """Detect whether a sign-out or another-device takeover dialog is visible.

    Returns `'kicked'`, `'signed_out'`, or `''`.
    """
    if root is None:
        return ""
    texts = _collect_visible_texts(root)
    if _contains_any(texts, _KICKED_LOGOUT_KEYWORDS):
        return "kicked"
    if _contains_any(texts, _SIGNED_OUT_KEYWORDS):
        return "signed_out"
    return ""


def find_logout_notice_dismiss_button(root: AtspiNode | None) -> AtspiNode | None:
    """Locate a modal confirmation button ('确定' / 'OK') on a WeChat sign-out alert dialog."""
    if root is None:
        return None
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role in {"push button", "button"} and node.display_text.strip().lower() in _LOGOUT_DISMISS_LABELS:
            return node
    return None


def detect_login_state(root: AtspiNode | None, wechat_running: bool) -> str:
    """Determine WeChat login state from the AT-SPI2 tree.

    Returns one of: 'online', 'qr_ready', 'confirm_wait', 'security_verify', 'offline'.
    """
    if not wechat_running or root is None:
        return "offline"

    texts = _collect_visible_texts(root)
    if _contains_any(texts, _SECURITY_KEYWORDS):
        return "security_verify"
    if _contains_any(texts, _CONFIRM_WAIT_KEYWORDS):
        return "confirm_wait"

    # A sign-out / takeover modal floating over the background chat workspace means signed out, not online!
    if detect_logout_reason(root):
        return "qr_ready"

    # Check for main logged-in workspace indicators first (search box, chat input, nav tabs).
    has_search = find_search_input(root) is not None
    has_chat_input = find_chat_input_box(root) is not None
    has_send_btn = find_send_button(root) is not None
    nav_markers = ("聊天", "通讯录", "chats", "contacts")
    nav_hits = sum(1 for kw in nav_markers if _contains_any(texts, (kw,)))
    if has_chat_input or has_send_btn or (has_search and nav_hits >= 1) or nav_hits >= 2:
        return "online"

    if _contains_any(texts, _QR_LOGIN_KEYWORDS):
        return "qr_ready"

    # Also treat a standalone button named "登录" as qr_ready.
    for node in root.iter_descendants():
        if node.role == "push button" and node.display_text.lower() in _RELOGIN_BUTTON_LABELS:
            return "qr_ready"

    return "offline"


def find_relogin_or_qr_target(root: AtspiNode) -> dict[str, Any]:
    """Locate '进入微信'/'登录'/'切换账号' button coordinates or QR code region bounds."""
    relogin_btn: AtspiNode | None = None
    switch_btn: AtspiNode | None = None
    qr_node: AtspiNode | None = None

    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        label_l = node.display_text.lower()
        if node.role in {"push button", "button", "link"}:
            if any(lbl == label_l or lbl in label_l for lbl in _SWITCH_ACCOUNT_LABELS):
                if switch_btn is None:
                    switch_btn = node
            elif any(lbl == label_l or lbl in label_l for lbl in _RELOGIN_BUTTON_LABELS):
                if relogin_btn is None:
                    relogin_btn = node
        if qr_node is None and node.has_bounds:
            is_qr_named = any(k in label_l for k in ("二维码", "qr", "qrcode"))
            is_qr_shape = (
                node.role in {"image", "icon", "canvas", "graphic"}
                and 100 <= node.width <= 420
                and 100 <= node.height <= 420
                and 0.8 <= (node.width / max(1, node.height)) <= 1.25
            )
            if is_qr_named or is_qr_shape:
                qr_node = node

    switch_center = switch_btn.center if (switch_btn and switch_btn.has_bounds) else None

    if relogin_btn is not None:
        return {
            "kind": "relogin_button",
            "label": relogin_btn.display_text,
            "bounds": relogin_btn.bounds if relogin_btn.has_bounds else None,
            "center": relogin_btn.center if relogin_btn.has_bounds else None,
            "node": relogin_btn,
            "switch_account_center": switch_center,
        }

    if qr_node is not None:
        return {
            "kind": "qr_region",
            "label": qr_node.display_text or "qr",
            "bounds": qr_node.bounds,
            "center": qr_node.center,
            "node": qr_node,
            "switch_account_center": switch_center,
        }

    return {
        "kind": "none",
        "label": "",
        "bounds": None,
        "center": None,
        "node": None,
        "switch_account_center": switch_center,
    }


def find_search_input(root: AtspiNode) -> AtspiNode | None:
    """Locate the left/top search input box in WeChat's main window."""
    fallback: AtspiNode | None = None
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in _INPUT_ROLES and "editable" not in node.states:
            continue
        label_l = f"{node.name} {node.text}".lower()
        if "搜索" in label_l or "search" in label_l:
            return node
        if fallback is None and node.has_bounds and node.x < 420 and node.y < 140:
            fallback = node
    return fallback


def find_search_candidates(root: AtspiNode) -> list[AtspiNode]:
    """Return selectable contact/group candidate rows from the active search dropdown."""
    search_box = find_search_input(root)
    candidates: list[AtspiNode] = []
    seen_ids: set[int] = set()

    def _add_if_candidate(node: AtspiNode) -> None:
        if id(node) in seen_ids or not node.is_visible:
            return
        label = node.display_text
        if not label:
            return
        if label.lower() in _SEARCH_SECTION_HEADERS:
            return
        seen_ids.add(id(node))
        candidates.append(node)

    # Pass 1: explicit search result containers (list/menu/popup named search/results).
    for container in root.iter_descendants():
        if not container.is_visible:
            continue
        cname = container.name.lower()
        if container.role in {"list", "menu", "popup menu", "table", "tree", "panel"} and any(
            k in cname for k in ("search", "搜索", "result", "结果", "candidate", "候选")
        ):
            for child in container.iter_descendants(include_self=False):
                if child.role in _CLICKABLE_ITEM_ROLES:
                    _add_if_candidate(child)

    if candidates:
        return candidates

    # Pass 2: geometric fallback directly under the search input box.
    if search_box is not None and search_box.has_bounds:
        min_y = search_box.bottom - 4
        max_x = max(search_box.right + 160, 420)
        for node in root.iter_descendants():
            if node is search_box or not node.is_visible or not node.has_bounds:
                continue
            if node.role not in {"list item", "menu item", "table cell", "tree item"}:
                continue
            if node.y >= min_y and node.x <= max_x:
                _add_if_candidate(node)

    return candidates


def _detect_chat_pane_min_x(root: AtspiNode, root_x: int, root_w: int) -> int:
    """Dynamically determine the right-hand chat pane left X boundary from Messages/Chats lists."""
    messages_x: int | None = None
    chats_right: int | None = None
    for node in root.iter_descendants():
        if not node.is_visible or not node.has_bounds:
            continue
        if node.role not in {"list", "panel", "scroll pane", "table"}:
            continue
        name_l = node.name.strip().lower()
        if name_l in {"messages", "消息", "消息列表", "chat messages"}:
            if node.width >= 200 and node.x >= root_x + 200:
                messages_x = node.x if messages_x is None else min(messages_x, node.x)
        elif name_l in {"chats", "会话", "会话列表", "聊天", "chat list"}:
            if node.width >= 100 and node.right <= root_x + int(root_w * 0.55):
                chats_right = node.right if chats_right is None else max(chats_right, node.right)
    if messages_x is not None:
        return messages_x
    if chats_right is not None:
        return chats_right
    return root_x + min(302, max(240, int(root_w * 0.235)))


def read_active_chat_title(root: AtspiNode) -> str | None:
    """Read the right-hand main chat pane top-bar header title (raw, preserving group count)."""
    root_x = root.x if root.has_bounds else 0
    root_y = root.y if root.has_bounds else 0
    root_w = root.width if root.has_bounds else 1280
    min_right_x = _detect_chat_pane_min_x(root, root_x, root_w)

    # Pass 1: explicitly named chat title / header nodes.
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        name_l = node.name.lower()
        if any(k in name_l for k in ("chat_title", "chat-title", "chat title", "聊天标题", "会话标题")):
            title = (node.text or node.name).strip()
            if title and title.lower() not in {"chat_title", "chat-title", "chat title", "聊天标题", "会话标题"}:
                return title
            # If the container itself is named chat_title/chat_header, inspect its child label.
            for child in node.iter_descendants(include_self=False):
                ctitle = child.display_text
                if ctitle and ctitle.lower() not in _HEADER_IGNORE_LABELS:
                    return ctitle
        if node.role in {"heading", "title bar"} and node.display_text:
            if not node.has_bounds or node.x >= min_right_x:
                if node.display_text.lower() not in _HEADER_IGNORE_LABELS:
                    return node.display_text

    # Pass 2: geometric detection in the right-hand main chat pane top bar.
    max_header_y = root_y + 115
    min_button_y = root_y + 36

    scored: list[tuple[int, int, str]] = []
    for node in root.iter_descendants():
        if not node.is_visible or not node.has_bounds:
            continue
        if node.role not in {"label", "heading", "static", "text", "push button"}:
            continue
        if "editable" in node.states:
            continue
        if node.role == "push button" and node.y < min_button_y:
            continue
        txt = node.display_text
        if not txt or txt.lower() in _HEADER_IGNORE_LABELS:
            continue
        if node.x >= min_right_x and node.y <= max_header_y:
            # Prefer leftmost, higher-priority role (heading/label before push button).
            role_rank = 0 if node.role in {"heading", "label", "static"} else 1
            scored.append((role_rank, node.x, txt))

    if scored:
        scored.sort(key=lambda item: (item[0], item[1]))
        return scored[0][2]

    return None


def find_mention_popup_candidates(root: AtspiNode, display_name: str) -> AtspiNode | None:
    """Locate matching member item in the group '@' mention selection popup."""
    target = display_name.strip()
    if not target:
        return None
    target_l = target.lower()

    popup_items: list[AtspiNode] = []
    fallback_items: list[AtspiNode] = []

    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        name_l = node.name.lower()
        is_mention_popup = (
            node.role in {"popup menu", "menu", "window"}
            or (
                node.role in {"list", "panel", "table"}
                and any(k in name_l for k in ("@", "mention", "提醒", "at_popup", "at-popup", "选择"))
            )
        )
        if is_mention_popup:
            for child in node.iter_descendants(include_self=False):
                if child.is_visible and child.role in _CLICKABLE_ITEM_ROLES and child.display_text:
                    popup_items.append(child)
        elif node.role in {"menu item", "list item", "table cell"} and child_in_chat_pane(node):
            if node.display_text:
                fallback_items.append(node)

    for pool in (popup_items, fallback_items):
        # 1. Exact match
        for item in pool:
            if item.display_text == target:
                return item
        # 2. Case-insensitive exact match
        for item in pool:
            if item.display_text.lower() == target_l:
                return item
        # 3. Substring match
        for item in pool:
            if target_l in item.display_text.lower():
                return item

    return None


def child_in_chat_pane(node: AtspiNode) -> bool:
    if not node.has_bounds:
        return True
    return node.x >= 300 and node.y >= 100


def find_chat_input_box(root: AtspiNode) -> AtspiNode | None:
    """Locate the main chat message composer input box in the right-hand pane."""
    search_box = find_search_input(root)
    candidates: list[tuple[int, AtspiNode]] = []

    for node in root.iter_descendants():
        if node is search_box or not node.is_visible:
            continue
        is_editable = node.role in _INPUT_ROLES or "editable" in node.states
        if not is_editable:
            continue
        label_l = f"{node.name} {node.text}".lower()
        if "搜索" in label_l or "search" in label_l:
            continue
        # Score candidates: prefer explicitly named input / right-bottom placement.
        score = 0
        if any(k in label_l for k in ("输入", "input", "message", "消息", "发送")):
            score += 100
        if node.has_bounds:
            if node.x >= 300:
                score += 50
            if node.y >= 300:
                score += 50
        candidates.append((score, node))

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def find_send_button(root: AtspiNode) -> AtspiNode | None:
    """Locate the '发送' / 'Send' push button in the right chat pane."""
    send_labels = {"发送", "发送(s)", "send", "send(s)"}
    best: AtspiNode | None = None
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {"push button", "button"}:
            continue
        if node.display_text.lower() in send_labels:
            if best is None or (node.has_bounds and node.y > best.y):
                best = node
    return best


_VOICE_SEND_KEYWORDS: tuple[str, ...] = (
    "按住说话",
    "发送语音",
    "语音消息",
    "发语音",
    "hold to talk",
    "send voice",
    "voice message",
)

_VOICE_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "语音聊天",
    "视频聊天",
    "语音通话",
    "视频通话",
    "语音输入",
    "语音转文字",
    "voice call",
    "video call",
    "voice input",
    "speech to text",
    "dictation",
)


def find_voice_button(root: AtspiNode) -> AtspiNode | None:
    """Locate WeChat 4.1.13+ hold-to-talk voice message button in the composer pane.

    Explicitly excludes top-bar VoIP call buttons ('语音聊天') and voice-to-text dictation
    buttons ('语音输入').
    """
    best: AtspiNode | None = None
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {"push button", "button", "toggle button", "icon", "label"}:
            continue
        if node.has_bounds and (node.x < 300 or node.y < 450):
            continue
        combined = f"{node.name} {node.text}".strip().lower()
        if not combined:
            continue
        if any(excl in combined for excl in _VOICE_EXCLUDE_KEYWORDS):
            continue
        if any(kw in combined for kw in _VOICE_SEND_KEYWORDS):
            if best is None or (node.has_bounds and node.y >= best.y):
                best = node
    return best


_PAYMENT_UNSUPPORTED_KEYWORDS: tuple[str, ...] = (
    "请在手机上查看",
    "请在手机端",
    "请使用手机微信",
    "当前版本暂不支持",
    "暂不支持在电脑",
    "手机微信查看",
    "view on phone",
    "mobile only",
)

_PAYMENT_ALREADY_DONE_KEYWORDS: tuple[str, ...] = (
    "已收款",
    "已存入零钱",
    "已被接收",
    "已退还",
    "手慢了",
    "红包派完了",
    "已被领完",
    "已过期",
)

_TRANSFER_ACTION_LABELS: tuple[str, ...] = (
    "确认收款",
    "收款",
    "立即收款",
    "confirm receipt",
)

_RED_PACKET_ACTION_LABELS: tuple[str, ...] = (
    "开",
    "開",
    "拆红包",
    "拆开",
    "open",
)


def find_payment_bubble(
    root: AtspiNode,
    *,
    kind: str,
    hint_texts: Sequence[str] = (),
) -> AtspiNode | None:
    """Locate the most recent (bottom-most) red-packet or transfer bubble in the chat message pane."""
    specific_hints: list[str] = []
    for raw in hint_texts:
        clean = str(raw or "").strip()
        if not clean:
            continue
        specific_hints.append(clean.lower())
        stripped_amt = clean.lstrip("￥¥ ").strip().lower()
        if stripped_amt and stripped_amt not in specific_hints:
            specific_hints.append(stripped_amt)

    generic_hints = ("转账", "待你收款", "收款") if kind == "transfer" else ("红包", "微信红包", "恭喜发财")
    scored: list[tuple[int, int, AtspiNode]] = []

    for node in root.iter_descendants():
        if not node.is_visible or not node.has_bounds:
            continue
        if "editable" in node.states:
            continue
        # Right-hand chat message list viewport (below header, above composer)
        if node.x < 300 or node.y < 85 or node.bottom > 625:
            continue
        combined = f"{node.name} {node.text}".strip().lower()
        if not combined:
            continue
        if specific_hints and any(h in combined for h in specific_hints):
            scored.append((2, node.y, node))
        elif any(g in combined for g in generic_hints):
            scored.append((1, node.y, node))

    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return scored[0][2]


def find_orange_payment_bubble_pillow(
    screen_png: bytes,
    *,
    viewport: tuple[int, int, int, int] = (320, 95, 1240, 615),
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating the bottom-most WeChat orange (#FA9D3B) payment card bubble."""
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    left = max(0, min(w - 1, viewport[0]))
    top = max(0, min(h - 1, viewport[1]))
    right = max(left + 1, min(w, viewport[2]))
    bottom = max(top + 1, min(h, viewport[3]))
    raw = img.tobytes()

    step = 4
    matching_rows: list[tuple[int, int, int, int]] = []  # (y, min_x, max_x, count)
    for y in range(top, bottom, step):
        row_off = y * w * 3
        xs: list[int] = []
        for x in range(left, right, step):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if r >= 215 and 125 <= g <= 185 and 30 <= b <= 105 and (r - g) >= 50 and (g - b) >= 45:
                xs.append(x)
        if len(xs) >= 12 and (xs[-1] - xs[0]) >= 100:
            matching_rows.append((y, xs[0], xs[-1], len(xs)))

    if len(matching_rows) < 8:
        return None

    # Group contiguous orange rows into bubble clusters and pick the bottom-most valid card
    clusters: list[list[tuple[int, int, int, int]]] = []
    cur: list[tuple[int, int, int, int]] = [matching_rows[0]]
    for row_info in matching_rows[1:]:
        if row_info[0] - cur[-1][0] <= step * 3:
            cur.append(row_info)
        else:
            clusters.append(cur)
            cur = [row_info]
    clusters.append(cur)

    valid_clusters = [c for c in clusters if (c[-1][0] - c[0][0]) >= 36]
    if not valid_clusters:
        return None
    chosen = valid_clusters[-1]
    mid_y = (chosen[0][0] + chosen[-1][0]) // 2
    min_x = min(r[1] for r in chosen)
    max_x = max(r[2] for r in chosen)
    return ((min_x + max_x) // 2, mid_y)


def inspect_payment_modal(root: AtspiNode | None, *, kind: str) -> dict[str, Any]:
    """Inspect an open red-packet or transfer popup dialog in the AT-SPI2 tree."""
    if root is None:
        return {"state": "unknown", "message": "", "button": None}

    # Prefer inspecting explicit dialog/alert/modal subtrees first if present
    dialogs = [
        n
        for n in root.iter_descendants(include_self=False)
        if n.is_visible and n.role in {"dialog", "alert", "frame", "window"} and n is not root
    ]
    search_roots = dialogs if dialogs else [root]
    texts: list[str] = []
    for sr in search_roots:
        texts.extend(_collect_visible_texts(sr))

    for txt in texts:
        tl = txt.lower()
        if any(k in tl for k in _PAYMENT_UNSUPPORTED_KEYWORDS):
            return {"state": "unsupported_on_desktop", "message": txt, "button": None}

    for txt in texts:
        tl = txt.lower()
        if any(k in tl for k in _PAYMENT_ALREADY_DONE_KEYWORDS):
            return {"state": "already_processed", "message": txt, "button": None}

    action_labels = _TRANSFER_ACTION_LABELS if kind == "transfer" else _RED_PACKET_ACTION_LABELS
    for sr in search_roots:
        for node in sr.iter_descendants():
            if not node.is_visible:
                continue
            if node.role not in {"push button", "button", "label", "icon", "panel"}:
                continue
            label = node.display_text.strip()
            if not label:
                continue
            ll = label.lower()
            if any(ll == act or (len(act) >= 2 and act in ll) for act in action_labels):
                return {"state": "actionable", "message": label, "button": node}

    return {"state": "unknown", "message": "", "button": None}


def find_payment_modal_button_pillow(screen_png: bytes, *, kind: str) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating green '收款' button or gold circular '開' button in centered modal."""
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    left, top = int(w * 0.25), int(h * 0.25)
    right, bottom = int(w * 0.75), int(h * 0.88)
    raw = img.tobytes()

    xs_all: list[int] = []
    ys_all: list[int] = []
    for y in range(top, bottom, 3):
        row_off = y * w * 3
        for x in range(left, right, 3):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if kind == "transfer":
                # WeChat primary green (#07C160)
                if g >= 165 and r <= 50 and b <= 125 and (g - r) >= 120:
                    xs_all.append(x)
                    ys_all.append(y)
            else:
                # WeChat red-packet gold '開' button (#EBCD9A)
                if r >= 205 and 175 <= g <= 225 and 115 <= b <= 175 and (r - b) >= 40:
                    xs_all.append(x)
                    ys_all.append(y)

    if len(xs_all) < 35:
        return None
    cx = sum(xs_all) // len(xs_all)
    cy = sum(ys_all) // len(ys_all)
    return (cx, cy)


_REVOKE_MENU_LABELS: tuple[str, ...] = ("撤回", "revoke", "recall")
_VOICE_TRANSCRIBE_MENU_LABELS: tuple[str, ...] = (
    "转文字",
    "语音转文字",
    "重新转文字",
    "转换文字",
    "convert to text",
    "transcribe",
)
_VOICE_COLLAPSE_MENU_LABELS: tuple[str, ...] = (
    "收起文字",
    "隐藏文字",
    "关闭转文字",
    "hide text",
    "collapse text",
)


def find_outgoing_message_bubble(
    root: AtspiNode,
    *,
    hint_text: str = "",
    outbound_offset: int = 0,
) -> AtspiNode | None:
    """Locate a self-sent (right-aligned) message bubble in the active chat viewport."""
    clean_hint = (hint_text or "").strip().lower()
    root_x = root.x if root.has_bounds else 0
    root_w = root.width if root.has_bounds else 1280
    right_threshold_center = root_x + int(root_w * 0.56)
    right_threshold_edge = root_x + int(root_w * 0.66)
    avatar_col_x = root_x + root_w - 75

    text_matches: list[tuple[int, int, AtspiNode]] = []
    right_bubbles: list[AtspiNode] = []

    for node in root.iter_descendants():
        if not node.is_visible or not node.has_bounds:
            continue
        if "editable" in node.states:
            continue
        if node.role in {"popup menu", "menu", "menu item", "dialog", "alert"}:
            continue
        if node.x < root_x + 320 or node.y < 85 or node.bottom > 630:
            continue
        if node.width < 20 or node.height < 18:
            continue
        # Skip the full-width message list container itself
        if node.width >= int(root_w * 0.60) and node.height >= 260:
            continue
        # Skip small square right-margin avatar icons
        if node.x >= avatar_col_x and node.width <= 56 and node.height <= 56:
            continue

        cx, _cy = node.center
        is_right = cx >= right_threshold_center or node.right >= right_threshold_edge
        combined = f"{node.name} {node.text}".strip().lower()

        if clean_hint and combined and clean_hint in combined:
            text_matches.append((1 if is_right else 0, node.y, node))
        if is_right:
            right_bubbles.append(node)

    if text_matches:
        text_matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return text_matches[0][2]

    if not right_bubbles:
        return None

    # Sort top-to-bottom and collapse nested child/parent nodes occupying the same bubble row
    right_bubbles.sort(key=lambda n: (n.center[1], -(n.width * n.height)))
    deduped: list[AtspiNode] = []
    for cand in right_bubbles:
        if deduped and abs(cand.center[1] - deduped[-1].center[1]) < 18:
            continue
        deduped.append(cand)

    idx = len(deduped) - 1 - max(0, int(outbound_offset))
    if 0 <= idx < len(deduped):
        return deduped[idx]
    return None


def find_outgoing_bubble_pillow(
    screen_png: bytes,
    *,
    outbound_offset: int = 0,
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating the N-th from bottom WeChat green (#95EC69) self-sent bubble."""
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    left = max(0, int(w * 0.48))
    right = min(w, int(w * 0.92))
    top = max(0, int(h * 0.11))
    bottom = min(h, int(h * 0.79))
    raw = img.tobytes()

    step = 3
    matching_rows: list[tuple[int, int, int]] = []
    for y in range(top, bottom, step):
        row_off = y * w * 3
        xs: list[int] = []
        for x in range(left, right, step):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            # Official WeChat 4.x outgoing green bubble (#95EC69 / #89D961)
            if g >= 185 and 80 <= r <= 180 and 65 <= b <= 145 and (g - b) >= 55 and (g - r) >= 40:
                xs.append(x)
        if len(xs) >= 8 and (xs[-1] - xs[0]) >= 30:
            matching_rows.append((y, xs[0], xs[-1]))

    if len(matching_rows) < 6:
        return None

    clusters: list[list[tuple[int, int, int]]] = []
    cur: list[tuple[int, int, int]] = [matching_rows[0]]
    for row_info in matching_rows[1:]:
        if row_info[0] - cur[-1][0] <= step * 3:
            cur.append(row_info)
        else:
            clusters.append(cur)
            cur = [row_info]
    clusters.append(cur)

    valid = [c for c in clusters if (c[-1][0] - c[0][0]) >= 18]
    if not valid:
        return None

    idx = len(valid) - 1 - max(0, int(outbound_offset))
    if not (0 <= idx < len(valid)):
        return None
    chosen = valid[idx]
    mid_y = (chosen[0][0] + chosen[-1][0]) // 2
    min_x = min(r[1] for r in chosen)
    max_x = max(r[2] for r in chosen)
    return ((min_x + max_x) // 2, mid_y)


def find_context_menu_revoke_item(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the '撤回' / 'Revoke' context menu item; strictly ignores '删除' and all other items."""
    if root is None:
        return None

    menus = [
        n
        for n in root.iter_descendants(include_self=False)
        if n.is_visible and n.role in {"popup menu", "menu", "window", "dialog"} and n is not root
    ]
    search_roots = menus if menus else [root]

    for sr in search_roots:
        for node in sr.iter_descendants():
            if not node.is_visible:
                continue
            if node.role not in {"menu item", "push button", "button", "label", "list item"}:
                continue
            label = node.display_text.strip().lower()
            if label in _REVOKE_MENU_LABELS:
                return node
    return None


def find_voice_message_bubble(
    root: AtspiNode,
    *,
    is_outbound: bool,
    side_offset: int = 0,
    duration_sec: int = 0,
) -> AtspiNode | None:
    """Locate an incoming (left) or outgoing (right) voice message bubble by side-relative offset."""
    _ = duration_sec
    if is_outbound:
        return find_outgoing_message_bubble(root, hint_text="", outbound_offset=side_offset)

    root_x = root.x if root.has_bounds else 0
    root_w = root.width if root.has_bounds else 1280
    left_min_x = root_x + 320
    left_avatar_max_x = root_x + 375
    right_threshold_center = root_x + int(root_w * 0.56)
    right_threshold_edge = root_x + int(root_w * 0.66)

    left_bubbles: list[AtspiNode] = []
    for node in root.iter_descendants():
        if not node.is_visible or not node.has_bounds:
            continue
        if "editable" in node.states:
            continue
        if node.role in {"popup menu", "menu", "menu item", "dialog", "alert"}:
            continue
        if node.x < left_min_x or node.y < 85 or node.bottom > 630:
            continue
        if node.width < 20 or node.height < 18:
            continue
        if node.width >= int(root_w * 0.60) and node.height >= 260:
            continue
        if node.x < left_avatar_max_x and node.width <= 56 and node.height <= 56:
            continue
        if node.height <= 24 and node.role in {"label", "static", "text"}:
            combined_l = f"{node.name} {node.text}".strip().lower()
            if not any(k in combined_l for k in ("语音", "voice", '"', "″", "秒")):
                continue

        cx, _cy = node.center
        if cx < right_threshold_center and node.right < right_threshold_edge:
            left_bubbles.append(node)

    if not left_bubbles:
        return None

    left_bubbles.sort(key=lambda n: (n.center[1], -(n.width * n.height)))
    deduped: list[AtspiNode] = []
    for cand in left_bubbles:
        if deduped and abs(cand.center[1] - deduped[-1].center[1]) < 18:
            continue
        deduped.append(cand)

    idx = len(deduped) - 1 - max(0, int(side_offset))
    if 0 <= idx < len(deduped):
        return deduped[idx]
    return None


def find_voice_bubble_pillow(
    screen_png: bytes,
    *,
    is_outbound: bool,
    side_offset: int = 0,
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating the N-th from bottom incoming white (#FFFFFF) or outgoing green bubble."""
    if is_outbound:
        return find_outgoing_bubble_pillow(screen_png, outbound_offset=side_offset)

    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    left = max(0, int(w * 0.29))
    right = min(w, int(w * 0.62))
    top = max(0, int(h * 0.11))
    bottom = min(h, int(h * 0.79))
    raw = img.tobytes()

    step = 3
    max_gap = 27  # bridges dark speaker wave icon inside a white voice bubble
    matching_rows: list[tuple[int, int, int]] = []
    for y in range(top, bottom, step):
        row_off = y * w * 3
        xs: list[int] = []
        for x in range(left, right, step):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            # Official WeChat 4.x incoming white bubble (#FFFFFF) against #F5F5F5/#EDEDED chat background
            if r >= 252 and g >= 252 and b >= 252:
                xs.append(x)
        if len(xs) < 8:
            continue

        best_seg: tuple[int, int] | None = None
        seg_start = xs[0]
        seg_prev = xs[0]
        for x in xs[1:]:
            if x - seg_prev <= max_gap:
                seg_prev = x
            else:
                if (seg_prev - seg_start) >= 42 and (best_seg is None or (seg_prev - seg_start) > (best_seg[1] - best_seg[0])):
                    best_seg = (seg_start, seg_prev)
                seg_start = x
                seg_prev = x
        if (seg_prev - seg_start) >= 42 and (best_seg is None or (seg_prev - seg_start) > (best_seg[1] - best_seg[0])):
            best_seg = (seg_start, seg_prev)

        if best_seg is not None:
            matching_rows.append((y, best_seg[0], best_seg[1]))

    if len(matching_rows) < 5:
        return None

    clusters: list[list[tuple[int, int, int]]] = []
    cur: list[tuple[int, int, int]] = [matching_rows[0]]
    for row_info in matching_rows[1:]:
        if row_info[0] - cur[-1][0] <= step * 3:
            cur.append(row_info)
        else:
            clusters.append(cur)
            cur = [row_info]
    clusters.append(cur)

    valid = [c for c in clusters if (c[-1][0] - c[0][0]) >= 18]
    if not valid:
        return None

    idx = len(valid) - 1 - max(0, int(side_offset))
    if not (0 <= idx < len(valid)):
        return None
    chosen = valid[idx]
    mid_y = (chosen[0][0] + chosen[-1][0]) // 2
    min_x = min(r[1] for r in chosen)
    max_x = max(r[2] for r in chosen)
    return ((min_x + max_x) // 2, mid_y)


def inspect_voice_context_menu(root: AtspiNode | None) -> dict[str, Any]:
    """Inspect an open message context menu for WeChat native '转文字' action (excluding '翻译')."""
    if root is None:
        return {"state": "missing", "item": None}

    menus = [
        n
        for n in root.iter_descendants(include_self=False)
        if n.is_visible and n.role in {"popup menu", "menu", "window", "dialog"} and n is not root
    ]
    search_roots = menus if menus else [root]

    collapse_item: AtspiNode | None = None
    for sr in search_roots:
        for node in sr.iter_descendants():
            if not node.is_visible:
                continue
            if node.role not in {"menu item", "push button", "button", "label", "list item"}:
                continue
            label = node.display_text.strip().lower()
            if label in _VOICE_TRANSCRIBE_MENU_LABELS:
                return {"state": "transcribe", "item": node}
            if collapse_item is None and label in _VOICE_COLLAPSE_MENU_LABELS:
                collapse_item = node

    if collapse_item is not None:
        return {"state": "already_expanded", "item": collapse_item}
    return {"state": "missing", "item": None}


def _exact_similarity(screen_gray: Image.Image, template_gray: Image.Image, x: int, y: int) -> float:
    tw, th = template_gray.size
    crop = screen_gray.crop((x, y, x + tw, y + th))
    diff = ImageChops.difference(crop, template_gray)
    hist = diff.histogram()
    total_pixels = tw * th
    if total_pixels <= 0:
        return 0.0
    weighted_sum = sum(val * count for val, count in enumerate(hist))
    return 1.0 - (weighted_sum / (255.0 * total_pixels))


def match_template_pillow(
    screen_png: bytes,
    template_png: bytes,
    threshold: float = 0.92,
) -> tuple[int, int] | None:
    """Lightweight pure-Pillow pixel template matcher (< 15 MiB, zero OpenCV/YOLO/OCR).

    Returns (center_x, center_y) of the best match with similarity >= threshold, or None.
    """
    screen_img = Image.open(io.BytesIO(screen_png)).convert("L")
    tmpl_img = Image.open(io.BytesIO(template_png)).convert("L")
    sw, sh = screen_img.size
    tw, th = tmpl_img.size

    if tw <= 0 or th <= 0 or tw > sw or th > sh:
        return None

    screen_buf = screen_img.tobytes()
    tmpl_buf = tmpl_img.tobytes()

    # Select up to 9 evenly distributed probe coordinates inside the template for fast coarse screening.
    xs = sorted({0, tw // 4, tw // 2, (3 * tw) // 4, tw - 1})
    ys = sorted({0, th // 4, th // 2, (3 * th) // 4, th - 1})
    probes: list[tuple[int, int, int]] = []
    for py in ys:
        for px in xs:
            probes.append((px, py, tmpl_buf[py * tw + px]))
            if len(probes) >= 9:
                break
        if len(probes) >= 9:
            break

    max_allowed_mean_diff = (1.0 - threshold) * 255.0
    # Generous coarse cutoff so real matches with slight noise never get pruned prematurely.
    coarse_cutoff = len(probes) * max_allowed_mean_diff * 2.5 + len(probes) * 6.0

    stride = 2 if (sw * sh) > 100_000 else 1
    max_x = sw - tw
    max_y = sh - th

    coarse_hits: list[tuple[float, int, int]] = []
    for y in range(0, max_y + 1, stride):
        row_base = y * sw
        for x in range(0, max_x + 1, stride):
            err = 0
            for px, py, tv in probes:
                sv = screen_buf[row_base + py * sw + (x + px)]
                err += sv - tv if sv >= tv else tv - sv
                if err > coarse_cutoff:
                    break
            else:
                coarse_hits.append((float(err), x, y))

    if not coarse_hits:
        return None

    # Sort best coarse candidates first and evaluate exact similarity on top candidates (+ neighborhood if strided).
    coarse_hits.sort(key=lambda item: item[0])
    evaluated: set[tuple[int, int]] = set()
    best_score = -1.0
    best_pos: tuple[int, int] | None = None

    for _, cx, cy in coarse_hits[:64]:
        offsets = range(-stride, stride + 1) if stride > 1 else (0,)
        for dy in offsets:
            ny = cy + dy
            if ny < 0 or ny > max_y:
                continue
            for dx in offsets:
                nx = cx + dx
                if nx < 0 or nx > max_x or (nx, ny) in evaluated:
                    continue
                evaluated.add((nx, ny))
                score = _exact_similarity(screen_img, tmpl_img, nx, ny)
                if score > best_score:
                    best_score = score
                    best_pos = (nx, ny)
                if best_score >= 0.9999:
                    return (nx + tw // 2, ny + th // 2)

    if best_pos is not None and best_score >= threshold:
        return (best_pos[0] + tw // 2, best_pos[1] + th // 2)
    return None


# ---------------------------------------------------------------------------
# 1-on-1 VoIP Call UI Inspection & Pillow Visual Fallbacks
# ---------------------------------------------------------------------------

_VOIP_VOICE_DIAL_LABELS: tuple[str, ...] = (
    "语音聊天",
    "语音通话",
    "voice call",
    "audio call",
)

_VOIP_VIDEO_DIAL_LABELS: tuple[str, ...] = (
    "视频聊天",
    "视频通话",
    "video call",
)

_VOIP_DIAL_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "按住说话",
    "发送语音",
    "语音消息",
    "发语音",
    "语音输入",
    "语音转文字",
    "hold to talk",
    "voice message",
    "voice input",
    "dictation",
)

_VOIP_GROUP_CALL_KEYWORDS: tuple[str, ...] = (
    "群语音",
    "群视频",
    "多人通话",
    "多人语音",
    "多人视频",
    "邀请你加入群聊",
    "加入群通话",
    "会议通话",
    "group call",
    "group voice",
    "group video",
    "conference call",
)

_VOIP_INCOMING_KEYWORDS: tuple[str, ...] = (
    "邀请你语音通话",
    "邀请你视频通话",
    "邀请你进行语音通话",
    "邀请你进行视频通话",
    "发来语音通话",
    "发来视频通话",
    "来电",
    "invited you to a voice call",
    "invited you to a video call",
    "incoming call",
    "incoming voice call",
    "incoming video call",
)

_VOIP_DIALING_KEYWORDS: tuple[str, ...] = (
    "正在等待对方接受邀请",
    "等待对方接受邀请",
    "等待对方接听",
    "正在呼叫",
    "呼叫中",
    "连接中",
    "正在连接",
    "waiting for",
    "calling",
    "dialing",
    "ringing",
)

_VOIP_VIDEO_HINT_KEYWORDS: tuple[str, ...] = (
    "视频通话",
    "视频聊天",
    "邀请你视频",
    "发来视频",
    "切到语音",
    "切换语音",
    "切换到语音",
    "摄像头",
    "开启摄像头",
    "关闭摄像头",
    "video call",
    "switch to voice",
    "camera",
)

_VOIP_ANSWER_LABELS: tuple[str, ...] = (
    "接受",
    "接听",
    "语音接听",
    "视频接听",
    "accept",
    "answer",
)

_VOIP_REJECT_LABELS: tuple[str, ...] = (
    "拒绝",
    "挂断",
    "拒接",
    "decline",
    "reject",
)

_VOIP_HANGUP_LABELS: tuple[str, ...] = (
    "挂断",
    "取消",
    "取消通话",
    "结束通话",
    "离开通话",
    "hang up",
    "hangup",
    "end call",
    "cancel",
)

_VOIP_MUTE_LABELS: tuple[str, ...] = (
    "静音",
    "取消静音",
    "麦克风",
    "麦克风已开",
    "麦克风已关",
    "开启麦克风",
    "关闭麦克风",
    "mute",
    "unmute",
    "microphone",
)

_VOIP_CAMERA_LABELS: tuple[str, ...] = (
    "摄像头",
    "开启摄像头",
    "关闭摄像头",
    "切到语音",
    "切换语音通话",
    "切换到语音通话",
    "camera",
    "switch to voice",
)

_VOIP_TIMER_RE = re.compile(r"^(?:\d{1,2}:)?\d{2}:\d{2}$")

_VOIP_BOILERPLATE_PHRASES: frozenset[str] = frozenset(
    {
        "微信",
        "wechat",
        "weixin",
        "voip",
        "语音通话",
        "视频通话",
        "语音聊天",
        "视频聊天",
        "通话中",
        "已接通",
        "静音",
        "取消静音",
        "麦克风",
        "扬声器",
        "免提",
        "摄像头",
        "开启摄像头",
        "关闭摄像头",
        "切到语音",
        "切换语音通话",
        "切换到语音通话",
        "接受",
        "接听",
        "语音接听",
        "视频接听",
        "拒绝",
        "拒接",
        "挂断",
        "取消",
        "取消通话",
        "结束通话",
        "最小化",
        "最大化",
        "关闭",
        "浮窗",
        "缩小",
    }
)

# ---------------------------------------------------------------------------
# WeChat 4.x Moments (朋友圈) AT-SPI2 locators
# ---------------------------------------------------------------------------

_MOMENTS_NAV_LABELS: frozenset[str] = frozenset({"朋友圈", "moments"})
_CHATS_NAV_LABELS: frozenset[str] = frozenset({"微信", "聊天", "wechat", "chats"})
_MOMENTS_REFRESH_LABELS: frozenset[str] = frozenset({"刷新", "refresh"})
_MOMENTS_CAMERA_KEYWORDS: tuple[str, ...] = (
    "发朋友圈",
    "拍照分享",
    "发表动态",
    "相机",
    "拍摄",
    "拍照",
    "camera",
    "new post",
)
_MOMENTS_SUBMIT_LABELS: frozenset[str] = frozenset({"发表", "post"})
_MOMENTS_WINDOW_CTRL_EXCLUDES: frozenset[str] = frozenset(
    {
        "最小化",
        "最大化",
        "关闭",
        "还原",
        "置顶",
        "取消置顶",
        "刷新",
        "minimize",
        "maximize",
        "close",
        "restore",
        "refresh",
    }
)


@dataclass
class VoipWindowSnapshot:
    """Structured snapshot of an active or ringing WeChat 4.x VoIP window."""

    state: str = "idle"  # idle | ringing_in | dialing_out | connected
    media: str = "voice"  # voice | video
    is_group_call: bool = False
    peer_name: str = ""
    duration_text: str = ""
    window_bounds: tuple[int, int, int, int] = (0, 0, 1280, 800)
    answer_button: AtspiNode | None = None
    reject_button: AtspiNode | None = None
    hangup_button: AtspiNode | None = None
    mute_button: AtspiNode | None = None
    camera_button: AtspiNode | None = None


def find_voip_dial_button(root: AtspiNode | None, *, media: str = "voice") -> AtspiNode | None:
    """Locate the 1-on-1 '语音聊天' or '视频聊天' trigger button in the right-hand chat pane."""
    if root is None:
        return None
    target_labels = _VOIP_VIDEO_DIAL_LABELS if media == "video" else _VOIP_VOICE_DIAL_LABELS
    candidates: list[tuple[int, AtspiNode]] = []
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {"push button", "button", "toggle button", "icon", "label", "menu item"}:
            continue
        if node.has_bounds and node.x < 300:
            continue
        combined = f"{node.name} {node.text}".strip().lower()
        if not combined:
            continue
        if any(excl in combined for excl in _VOIP_DIAL_EXCLUDE_KEYWORDS):
            continue
        disp = node.display_text.strip().lower()
        if any(disp == lbl or lbl in combined for lbl in target_labels):
            role_score = 10 if node.role in {"push button", "button"} else 5
            pos_score = 5 if (node.has_bounds and (node.y <= 130 or node.y >= 440)) else 0
            candidates.append((role_score + pos_score, node))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _match_voip_button(node: AtspiNode, labels: Sequence[str]) -> bool:
    if not node.is_visible:
        return False
    if node.role not in {"push button", "button", "toggle button", "icon", "label", "panel"}:
        return False
    disp = node.display_text.strip().lower()
    name_l = node.name.strip().lower()
    for lbl in labels:
        ll = lbl.lower()
        if disp == ll or name_l == ll:
            return True
        if len(ll) >= 3 and (ll in disp or ll in name_l):
            return True
    return False


def _extract_voip_peer_name(texts: Sequence[str]) -> str:
    """Extract the remote contact's display name from VoIP window text nodes."""
    for raw in texts:
        txt = raw.strip()
        if not txt:
            continue
        low = txt.lower()
        if low in _VOIP_BOILERPLATE_PHRASES or _VOIP_TIMER_RE.match(txt):
            continue
        # Strip inline invitation suffix like "张三 邀请你语音通话"
        for suffix in (
            "邀请你进行语音通话",
            "邀请你进行视频通话",
            "邀请你语音通话",
            "邀请你视频通话",
            "发来语音通话",
            "发来视频通话",
        ):
            if suffix in txt and txt != suffix:
                prefix = txt.split(suffix, 1)[0].strip(" ：:·-")
                if prefix and prefix.lower() not in _VOIP_BOILERPLATE_PHRASES:
                    return prefix
        if any(k in low for k in (*_VOIP_INCOMING_KEYWORDS, *_VOIP_DIALING_KEYWORDS, *_VOIP_GROUP_CALL_KEYWORDS)):
            continue
        if any(k in low for k in ("等待对方", "正在呼叫", "连接中", "通话时长", "网络质量", "摄像头", "麦克风")):
            continue
        if 1 <= len(txt) <= 48:
            return txt
    return ""


def _has_voip_control_button(container: AtspiNode) -> bool:
    return any(
        _match_voip_button(n, (*_VOIP_ANSWER_LABELS, *_VOIP_REJECT_LABELS, *_VOIP_HANGUP_LABELS))
        and n.role in {"push button", "button", "toggle button"}
        for n in container.iter_descendants()
    )


def _find_voip_container(root: AtspiNode) -> AtspiNode | None:
    """Locate a dedicated VoIP window/dialog separate from the main chat workspace."""
    top_containers: list[AtspiNode] = []
    for child in root.children:
        if not child.is_visible:
            continue
        if child.role in {"frame", "window", "dialog", "alert"}:
            top_containers.append(child)

    # Pass 1: explicitly named VoIP window/dialog/frame (or panel that actually has VoIP control buttons)
    for node in root.iter_descendants(include_self=False):
        if not node.is_visible:
            continue
        if node.role not in {"frame", "window", "dialog", "alert", "panel"}:
            continue
        if find_search_input(node) is not None or find_chat_input_box(node) is not None:
            continue
        if node.role == "panel" and not _has_voip_control_button(node):
            # Never match message-bubble panels in chat history that lack live VoIP action buttons
            continue
        nl = f"{node.name} {node.text}".strip().lower()
        if any(k in nl for k in ("voip", "语音通话", "视频通话", "通话窗口", "来电", "voice call", "video call")):
            return node

    # Pass 2: top-level secondary window/dialog without main workspace search/composer widgets
    for cand in top_containers:
        if find_search_input(cand) is not None or find_chat_input_box(cand) is not None:
            continue
        texts = _collect_visible_texts(cand)
        has_timer = any(_VOIP_TIMER_RE.match(t.strip()) for t in texts)
        has_kw = _contains_any(texts, (*_VOIP_INCOMING_KEYWORDS, *_VOIP_DIALING_KEYWORDS))
        if has_timer or has_kw or _has_voip_control_button(cand):
            return cand

    # Pass 3: root itself IS a standalone VoIP window (no search bar and no chat composer)
    if find_search_input(root) is None and find_chat_input_box(root) is None:
        texts = _collect_visible_texts(root)
        has_timer = any(_VOIP_TIMER_RE.match(t.strip()) for t in texts)
        has_kw = _contains_any(texts, (*_VOIP_INCOMING_KEYWORDS, *_VOIP_DIALING_KEYWORDS))
        if has_timer or has_kw or _has_voip_control_button(root):
            return root

    return None


def inspect_voip_window(root: AtspiNode | None) -> VoipWindowSnapshot:
    """Inspect the AT-SPI2 tree for an active or ringing WeChat VoIP window.

    Strictly ignores main chat history bubbles so past `Type 50` call records never
    trigger false-positive active call states.
    """
    if root is None:
        return VoipWindowSnapshot()

    container = _find_voip_container(root)
    if container is None:
        return VoipWindowSnapshot()

    texts = _collect_visible_texts(container)
    bounds = container.bounds if container.has_bounds else (root.bounds if root.has_bounds else (0, 0, 1280, 800))

    answer_btn: AtspiNode | None = None
    reject_btn: AtspiNode | None = None
    hangup_btn: AtspiNode | None = None
    mute_btn: AtspiNode | None = None
    camera_btn: AtspiNode | None = None

    for node in container.iter_descendants():
        if not node.is_visible:
            continue
        if answer_btn is None and _match_voip_button(node, _VOIP_ANSWER_LABELS):
            answer_btn = node
        if reject_btn is None and _match_voip_button(node, _VOIP_REJECT_LABELS):
            reject_btn = node
        if hangup_btn is None and _match_voip_button(node, _VOIP_HANGUP_LABELS):
            hangup_btn = node
        if mute_btn is None and _match_voip_button(node, _VOIP_MUTE_LABELS):
            mute_btn = node
        if camera_btn is None and _match_voip_button(node, _VOIP_CAMERA_LABELS):
            camera_btn = node

    duration_text = ""
    for t in texts:
        ts = t.strip()
        if _VOIP_TIMER_RE.match(ts):
            duration_text = ts
            break

    is_group = _contains_any(texts, _VOIP_GROUP_CALL_KEYWORDS)
    is_video = _contains_any(texts, _VOIP_VIDEO_HINT_KEYWORDS) or camera_btn is not None
    media = "video" if is_video else "voice"

    has_incoming_kw = _contains_any(texts, _VOIP_INCOMING_KEYWORDS)
    has_dialing_kw = _contains_any(texts, _VOIP_DIALING_KEYWORDS)

    if answer_btn is not None or (has_incoming_kw and not duration_text):
        state = "ringing_in"
    elif duration_text:
        state = "connected"
    elif has_dialing_kw:
        state = "dialing_out"
    elif hangup_btn is not None or mute_btn is not None:
        state = "connected"
    else:
        return VoipWindowSnapshot()

    if reject_btn is None:
        reject_btn = hangup_btn
    if hangup_btn is None:
        hangup_btn = reject_btn

    peer_name = _extract_voip_peer_name(texts)
    return VoipWindowSnapshot(
        state=state,
        media=media,
        is_group_call=is_group,
        peer_name=peer_name,
        duration_text=duration_text,
        window_bounds=bounds,
        answer_button=answer_btn,
        reject_button=reject_btn,
        hangup_button=hangup_btn,
        mute_button=mute_btn,
        camera_button=camera_btn,
    )


def find_voip_action_buttons_pillow(
    screen_png: bytes,
    *,
    bounds: tuple[int, int, int, int] | None = None,
) -> dict[str, tuple[int, int] | None]:
    """Pure-Pillow fallback locating circular green Accept (#07C160) & red Hangup/Reject (#FA5151) buttons."""
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    bx, by, bw, bh = bounds if (bounds and bounds[2] > 0 and bounds[3] > 0) else (0, 0, w, h)
    left = max(0, min(w - 1, bx + int(bw * 0.05)))
    right = max(left + 1, min(w, bx + int(bw * 0.95)))
    top = max(0, min(h - 1, by + int(bh * 0.42)))
    bottom = max(top + 1, min(h, by + int(bh * 0.98)))
    raw = img.tobytes()

    green_pts: list[tuple[int, int]] = []
    red_pts: list[tuple[int, int]] = []
    step = 3
    for y in range(top, bottom, step):
        row_off = y * w * 3
        for x in range(left, right, step):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            # WeChat VoIP accept green (#07C160 / #2BA245)
            if g >= 165 and r <= 65 and b <= 130 and (g - r) >= 110:
                green_pts.append((x, y))
            # WeChat VoIP hangup/reject red (#FA5151 / #E64340)
            elif r >= 195 and g <= 105 and b <= 105 and (r - g) >= 105:
                red_pts.append((x, y))

    accept_center: tuple[int, int] | None = None
    hangup_center: tuple[int, int] | None = None
    if len(green_pts) >= 20:
        accept_center = (
            sum(p[0] for p in green_pts) // len(green_pts),
            sum(p[1] for p in green_pts) // len(green_pts),
        )
    if len(red_pts) >= 20:
        hangup_center = (
            sum(p[0] for p in red_pts) // len(red_pts),
            sum(p[1] for p in red_pts) // len(red_pts),
        )
    return {"accept": accept_center, "hangup": hangup_center}


def find_moments_nav_button(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the left-sidebar '朋友圈' / 'Moments' navigation button in WeChat's main window."""
    if root is None:
        return None
    scored: list[tuple[int, AtspiNode]] = []
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {
            "push button",
            "button",
            "toggle button",
            "radio button",
            "page tab",
            "list item",
            "icon",
            "label",
        }:
            continue
        label_l = node.display_text.strip().lower()
        name_l = node.name.strip().lower()
        if label_l not in _MOMENTS_NAV_LABELS and name_l not in _MOMENTS_NAV_LABELS:
            continue
        score = 50
        if node.role in {"push button", "button", "toggle button", "page tab"}:
            score += 30
        if node.has_bounds and node.x < 140:
            score += 40
        scored.append((score, node))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def find_chats_nav_button(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the left-sidebar '微信' / '聊天' / 'Chats' navigation tab to restore chat focus."""
    if root is None:
        return None
    scored: list[tuple[int, AtspiNode]] = []
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {
            "push button",
            "button",
            "toggle button",
            "radio button",
            "page tab",
            "list item",
            "icon",
        }:
            continue
        label_l = node.display_text.strip().lower()
        name_l = node.name.strip().lower()
        if label_l not in _CHATS_NAV_LABELS and name_l not in _CHATS_NAV_LABELS:
            continue
        score = 20
        if node.has_bounds and node.x < 140:
            score += 60
        if node.has_bounds and node.y < 240:
            score += 20
        scored.append((score, node))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def find_moments_window(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the standalone WeChat Moments ('朋友圈') window/frame/panel if currently open."""
    if root is None:
        return None
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role in {"frame", "window", "dialog", "panel"}:
            title_l = (node.name or node.text).strip().lower()
            if title_l in _MOMENTS_NAV_LABELS:
                return node
    # Also check if a top heading inside a child window/frame says '朋友圈'
    for win in root.children:
        if not win.is_visible:
            continue
        for child in win.iter_descendants():
            if not child.is_visible:
                continue
            if child.role in {"heading", "title bar", "label"} and child.display_text.strip().lower() in _MOMENTS_NAV_LABELS:
                if not child.has_bounds or child.y <= (win.y + 90 if win.has_bounds else 120):
                    return win
    return None


def find_moments_refresh_button(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the top-bar '刷新' / 'Refresh' button inside the Moments window."""
    mwin = find_moments_window(root) or root
    if mwin is None:
        return None
    max_top_y = (mwin.y + 130) if mwin.has_bounds else 160
    for node in mwin.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {"push button", "button", "icon", "label"}:
            continue
        label_l = node.display_text.strip().lower()
        name_l = node.name.strip().lower()
        if label_l in _MOMENTS_REFRESH_LABELS or name_l in _MOMENTS_REFRESH_LABELS:
            if not node.has_bounds or node.y <= max_top_y:
                return node
    return None


def find_moments_camera_button(
    root: AtspiNode | None,
) -> tuple[AtspiNode | None, tuple[int, int] | None]:
    """Locate the top-bar Camera / Post entry button in the Moments window.

    Returns `(node_or_None, center_coords_or_None)`. Supports both labeled AT-SPI buttons
    ('相机' / '发朋友圈' / top-bar '发表') and geometric fallback next to top-bar controls.
    """
    mwin = find_moments_window(root) or root
    if mwin is None:
        return None, None

    win_y = mwin.y if mwin.has_bounds else 0
    win_x = mwin.x if mwin.has_bounds else 0
    win_w = mwin.width if mwin.has_bounds else 0
    max_top_y = win_y + 130

    # Pass 1: Explicitly named camera / publish entry button in the top bar
    best_top_post: AtspiNode | None = None
    for node in mwin.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {"push button", "button", "icon", "label"}:
            continue
        combined = f"{node.name} {node.text}".strip().lower()
        if not combined or combined in _MOMENTS_WINDOW_CTRL_EXCLUDES:
            continue
        if node.has_bounds and node.y > max_top_y:
            continue
        if any(kw in combined for kw in _MOMENTS_CAMERA_KEYWORDS):
            return node, (node.center if node.has_bounds else None)
        if node.display_text.strip().lower() in _MOMENTS_SUBMIT_LABELS:
            # A '发表' button situated in the top header bar (y <= win_y + 90) is the camera entry;
            # composer's bottom '发表' submit button sits much lower.
            if not node.has_bounds or node.y <= win_y + 90:
                best_top_post = node

    if best_top_post is not None:
        return best_top_post, (best_top_post.center if best_top_post.has_bounds else None)

    # Pass 2: Unlabeled button in the top-left / top-right header bar of Moments window
    # (In WeChat 4.x desktop Moments window, header has [刷新] [相机/发表] or [相机] left of window controls)
    refresh_btn = find_moments_refresh_button(mwin)
    if refresh_btn is not None and refresh_btn.has_bounds:
        # Look for a sibling button immediately to the right of Refresh on the same top row
        siblings: list[tuple[int, AtspiNode]] = []
        for node in mwin.iter_descendants():
            if node is refresh_btn or not node.is_visible or not node.has_bounds:
                continue
            if node.role not in {"push button", "button", "icon"}:
                continue
            if node.display_text.strip().lower() in _MOMENTS_WINDOW_CTRL_EXCLUDES:
                continue
            if abs(node.center[1] - refresh_btn.center[1]) <= 24 and node.x >= refresh_btn.right - 4:
                # Exclude far-right window minimize/maximize/close controls if window is wide
                if win_w > 0 and node.x > win_x + win_w - 110:
                    continue
                siblings.append((node.x, node))
        if siblings:
            siblings.sort(key=lambda pair: pair[0])
            chosen = siblings[0][1]
            return chosen, chosen.center

    # Pass 3: Geometric fallback on an open Moments window with valid bounds
    if mwin is not root and mwin.has_bounds and mwin.width >= 360 and mwin.height >= 400:
        # Top-left second toolbar slot (next to Refresh) or top-right camera slot
        if refresh_btn is not None and refresh_btn.has_bounds:
            return None, (refresh_btn.right + 24, refresh_btn.center[1])
        return None, (mwin.x + 76, mwin.y + 26)

    return None, None


def find_moments_composer_input(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the editable caption/text input inside the Moments publish composer."""
    search_root = find_moments_window(root) or root
    if search_root is None:
        return None

    candidates: list[tuple[int, AtspiNode]] = []
    for node in search_root.iter_descendants():
        if not node.is_visible:
            continue
        is_editable = node.role in _INPUT_ROLES or "editable" in node.states
        if not is_editable:
            continue
        combined = f"{node.name} {node.text}".strip().lower()
        if "搜索" in combined or "search" in combined:
            continue
        score = 40
        if any(k in combined for k in ("想法", "这一刻", "发表", "朋友圈", "说点什么", "moment", "thought")):
            score += 100
        if search_root is not root:
            score += 50
        candidates.append((score, node))

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def find_moments_submit_button(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the bottom '发表' / 'Post' submit button inside the Moments composer."""
    search_root = find_moments_window(root) or root
    if search_root is None:
        return None

    win_y = search_root.y if search_root.has_bounds else 0
    candidates: list[tuple[int, AtspiNode]] = []
    for node in search_root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {"push button", "button", "label"}:
            continue
        label_l = node.display_text.strip().lower()
        name_l = node.name.strip().lower()
        if label_l not in _MOMENTS_SUBMIT_LABELS and name_l not in _MOMENTS_SUBMIT_LABELS:
            continue
        # Prefer lower `y` (composer footer) over top-bar header buttons
        y_score = (node.y - win_y) if node.has_bounds else 200
        role_bonus = 100 if node.role in {"push button", "button"} else 0
        candidates.append((role_bonus + y_score, node))

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def find_moments_clickable_by_labels(
    root: AtspiNode | None,
    labels: Sequence[str],
) -> AtspiNode | None:
    """Locate a clickable row/button inside the Moments composer matching any of `labels`."""
    search_root = find_moments_window(root) or root
    if search_root is None:
        return None
    targets = [lbl.strip().lower() for lbl in labels if lbl.strip()]
    if not targets:
        return None

    for exact in (True, False):
        for node in search_root.iter_descendants():
            if not node.is_visible:
                continue
            if node.role not in _CLICKABLE_ITEM_ROLES and node.role not in {"radio button", "check box", "toggle button"}:
                continue
            txt = node.display_text.strip().lower()
            name_l = node.name.strip().lower()
            for t in targets:
                if exact and (txt == t or name_l == t):
                    return node
                if not exact and ((txt and t in txt) or (name_l and t in name_l)):
                    return node
    return None


# ---------------------------------------------------------------------------
# Generic Chat Bubble, Avatar, Context Menu & New Friends AT-SPI2 Locators
# ---------------------------------------------------------------------------

_CONTACTS_NAV_LABELS: frozenset[str] = frozenset({"通讯录", "联系人", "contacts"})
_NEW_FRIENDS_LABELS: frozenset[str] = frozenset({"新的朋友", "新朋友", "new friends"})
_FRIEND_ACCEPT_BTN_LABELS: tuple[str, ...] = ("接受", "前往验证", "通过验证", "通过", "accept")
_FRIEND_ALREADY_LABELS: tuple[str, ...] = ("已添加", "已过期", "已拒绝", "等待验证", "added", "expired")
_FRIEND_CONFIRM_BTN_LABELS: frozenset[str] = frozenset({"确定", "完成", "通过", "done", "ok", "confirm"})


def find_context_menu_item(root: AtspiNode | None, labels: Sequence[str]) -> AtspiNode | None:
    """Locate a context menu item matching any label in `labels` (exact match first)."""
    if root is None:
        return None
    targets = [lbl.strip().lower() for lbl in labels if lbl.strip()]
    if not targets:
        return None

    menus = [
        n
        for n in root.iter_descendants(include_self=False)
        if n.is_visible and n.role in {"popup menu", "menu", "window", "dialog"} and n is not root
    ]
    search_roots = menus if menus else [root]

    for exact in (True, False):
        for sr in search_roots:
            for node in sr.iter_descendants():
                if not node.is_visible:
                    continue
                if node.role not in {"menu item", "push button", "button", "label", "list item"}:
                    continue
                txt = node.display_text.strip().lower()
                name_l = node.name.strip().lower()
                for t in targets:
                    if exact and (txt == t or name_l == t):
                        return node
                    if not exact and len(t) >= 3 and ((txt and t in txt) or (name_l and t in name_l)):
                        return node
    return None


def find_chat_message_bubble(
    root: AtspiNode,
    *,
    is_outbound: bool,
    side_offset: int = 0,
    hint_text: str = "",
) -> AtspiNode | None:
    """Locate an incoming (left) or outgoing (right) message bubble by text hint or side-relative offset."""
    if is_outbound:
        return find_outgoing_message_bubble(root, hint_text=hint_text, outbound_offset=side_offset)

    clean_hint = (hint_text or "").strip().lower()
    root_x = root.x if root.has_bounds else 0
    root_w = root.width if root.has_bounds else 1280
    left_min_x = root_x + 320
    left_avatar_max_x = root_x + 375
    right_threshold_center = root_x + int(root_w * 0.56)
    right_threshold_edge = root_x + int(root_w * 0.66)

    text_matches: list[tuple[int, int, AtspiNode]] = []
    left_bubbles: list[AtspiNode] = []

    for node in root.iter_descendants():
        if not node.is_visible or not node.has_bounds:
            continue
        if "editable" in node.states:
            continue
        if node.role in {"popup menu", "menu", "menu item", "dialog", "alert"}:
            continue
        if node.x < left_min_x or node.y < 85 or node.bottom > 630:
            continue
        if node.width < 20 or node.height < 18:
            continue
        if node.width >= int(root_w * 0.60) and node.height >= 260:
            continue
        if node.x < left_avatar_max_x and node.width <= 56 and node.height <= 56:
            continue

        cx, _cy = node.center
        is_left = cx < right_threshold_center and node.right < right_threshold_edge
        combined = f"{node.name} {node.text}".strip().lower()
        if clean_hint and combined and clean_hint in combined:
            text_matches.append((1 if is_left else 0, node.y, node))
        if is_left:
            left_bubbles.append(node)

    if text_matches:
        text_matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return text_matches[0][2]

    if not left_bubbles:
        return None

    left_bubbles.sort(key=lambda n: (n.center[1], -(n.width * n.height)))
    deduped: list[AtspiNode] = []
    for cand in left_bubbles:
        if deduped and abs(cand.center[1] - deduped[-1].center[1]) < 18:
            continue
        deduped.append(cand)

    idx = len(deduped) - 1 - max(0, int(side_offset))
    if 0 <= idx < len(deduped):
        return deduped[idx]
    return None


def find_chat_bubble_pillow(
    screen_png: bytes,
    *,
    is_outbound: bool,
    side_offset: int = 0,
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating incoming white (#FFFFFF) or outgoing green (#95EC69) message bubbles."""
    return find_voice_bubble_pillow(screen_png, is_outbound=is_outbound, side_offset=side_offset)


def find_message_avatar_coords(
    root: AtspiNode,
    *,
    bubble_node: AtspiNode | None,
    bubble_coords: tuple[int, int] | None,
    is_outbound: bool,
    sender_name: str = "",
) -> tuple[AtspiNode | None, tuple[int, int] | None]:
    """Locate the avatar icon adjacent to a chat message bubble for right-click '拍一拍'."""
    root_x = root.x if root.has_bounds else 0
    root_w = root.width if root.has_bounds else 1280
    ref_y = (
        bubble_node.y
        if (bubble_node is not None and bubble_node.has_bounds)
        else (bubble_coords[1] if bubble_coords is not None else -1)
    )
    clean_sender = (sender_name or "").strip().lower()

    if ref_y >= 80:
        scored: list[tuple[int, AtspiNode]] = []
        for node in root.iter_descendants():
            if not node.is_visible or not node.has_bounds:
                continue
            if node is bubble_node:
                continue
            if node.role not in {"push button", "button", "image", "icon", "panel", "label"}:
                continue
            if not (16 <= node.width <= 64 and 16 <= node.height <= 64):
                continue
            if abs(node.y - ref_y) > 40 and abs(node.center[1] - ref_y) > 40:
                continue
            if not is_outbound:
                max_x = bubble_node.x + 4 if (bubble_node is not None and bubble_node.has_bounds) else (root_x + 390)
                if not (root_x + 310 <= node.x <= max_x):
                    continue
            else:
                min_x = (
                    bubble_node.right - 4
                    if (bubble_node is not None and bubble_node.has_bounds)
                    else (root_x + root_w - 95)
                )
                if node.x < min_x:
                    continue

            score = 50 - min(40, abs(node.y - ref_y))
            combined = f"{node.name} {node.text}".strip().lower()
            if "头像" in combined or "avatar" in combined:
                score += 40
            if clean_sender and clean_sender in combined:
                score += 50
            scored.append((score, node))

        if scored:
            scored.sort(key=lambda item: item[0], reverse=True)
            best = scored[0][1]
            return best, best.center

    # Geometric fallback adjacent to the message bubble
    if bubble_node is not None and bubble_node.has_bounds:
        ay = bubble_node.y + min(18, max(10, bubble_node.height // 2))
        if not is_outbound:
            ax = max(root_x + 340, bubble_node.x - 24)
        else:
            ax = min(root_x + root_w - 28, bubble_node.right + 24)
        return None, (ax, ay)

    if bubble_coords is not None:
        ax = (root_x + 348) if not is_outbound else (root_x + root_w - 44)
        return None, (ax, bubble_coords[1])

    return None, None


def find_contacts_nav_button(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the left-sidebar '通讯录' / 'Contacts' navigation tab."""
    if root is None:
        return None
    scored: list[tuple[int, AtspiNode]] = []
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {
            "push button",
            "button",
            "toggle button",
            "radio button",
            "page tab",
            "list item",
            "icon",
            "label",
        }:
            continue
        label_l = node.display_text.strip().lower()
        name_l = node.name.strip().lower()
        if label_l not in _CONTACTS_NAV_LABELS and name_l not in _CONTACTS_NAV_LABELS:
            continue
        score = 30
        if node.has_bounds and node.x < 140:
            score += 60
        scored.append((score, node))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def find_new_friends_entry(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the '新的朋友' / 'New Friends' row inside the Contacts list pane."""
    if root is None:
        return None
    scored: list[tuple[int, AtspiNode]] = []
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in _CLICKABLE_ITEM_ROLES:
            continue
        txt_l = node.display_text.strip().lower()
        name_l = node.name.strip().lower()
        if not any(lbl == txt_l or lbl == name_l or lbl in txt_l for lbl in _NEW_FRIENDS_LABELS):
            continue
        score = 40
        if node.has_bounds and 50 <= node.x <= 360:
            score += 50
        scored.append((score, node))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def find_friend_request_accept_button(
    root: AtspiNode | None,
    *,
    nickname: str,
    greeting: str = "",
) -> AtspiNode | None:
    """Locate the '接受' / '前往验证' button specifically matching applicant `nickname`."""
    if root is None:
        return None
    clean_nick = (nickname or "").strip().lower()
    clean_greet = (greeting or "").strip().lower()

    # Locate matching applicant text anchor(s) in the right-hand pane (`x >= 300`)
    anchors: list[AtspiNode] = []
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.has_bounds and node.x < 300:
            continue
        combined = f"{node.name} {node.text}".strip().lower()
        if not combined:
            continue
        if clean_nick and clean_nick in combined:
            anchors.append(node)
        elif not clean_nick and clean_greet and clean_greet in combined:
            anchors.append(node)

    if (clean_nick or clean_greet) and not anchors:
        return None

    # Find visible '接受' / '前往验证' buttons in the right-hand pane
    buttons: list[AtspiNode] = []
    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if node.role not in {"push button", "button", "label", "list item"}:
            continue
        if node.has_bounds and node.x < 300:
            continue
        lbl = node.display_text.strip().lower()
        if not lbl or any(done in lbl for done in _FRIEND_ALREADY_LABELS):
            continue
        if any(lbl == act or act in lbl for act in _FRIEND_ACCEPT_BTN_LABELS):
            buttons.append(node)

    if not buttons:
        return None
    if not anchors:
        return buttons[0]

    # Pick the accept button vertically closest (`|dy| <= 64` when bounds available) to an applicant anchor
    best_pair: tuple[int, AtspiNode] | None = None
    for btn in buttons:
        if not btn.has_bounds:
            return btn
        for anc in anchors:
            if not anc.has_bounds:
                return btn
            dy = abs(btn.center[1] - anc.center[1])
            if dy <= 72 and (best_pair is None or dy < best_pair[0]):
                best_pair = (dy, btn)
    return best_pair[1] if best_pair is not None else None


def inspect_friend_accept_dialog(root: AtspiNode | None) -> dict[str, AtspiNode | None]:
    """Inspect the '通过朋友验证' confirmation dialog for optional remark input and confirm button."""
    if root is None:
        return {"remark_input": None, "confirm_button": None}

    dialogs = [
        n
        for n in root.iter_descendants(include_self=False)
        if n.is_visible and n.role in {"dialog", "alert", "frame", "window"} and n is not root
    ]
    search_roots = dialogs if dialogs else [root]

    remark_input: AtspiNode | None = None
    fallback_input: AtspiNode | None = None
    confirm_button: AtspiNode | None = None

    for sr in search_roots:
        for node in sr.iter_descendants():
            if not node.is_visible:
                continue
            combined = f"{node.name} {node.text}".strip().lower()
            is_editable = node.role in _INPUT_ROLES or "editable" in node.states
            if is_editable and "搜索" not in combined and "search" not in combined:
                if remark_input is None and any(k in combined for k in ("备注", "remark", "alias")):
                    remark_input = node
                elif fallback_input is None and sr is not root:
                    fallback_input = node
            if confirm_button is None and node.role in {"push button", "button", "label"}:
                lbl = node.display_text.strip().lower()
                if lbl in _FRIEND_CONFIRM_BTN_LABELS:
                    confirm_button = node

    return {
        "remark_input": remark_input or fallback_input,
        "confirm_button": confirm_button,
    }
