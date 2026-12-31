"""Linux AT-SPI2 backend with dedicated single-thread executor, defunct pruning, and async helpers."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from wechat_box.protocols import AtspiBackend
from wechat_box.ui.locators_voip import _is_voip_candidate_subtree
from wechat_box.ui.models import _CLICKABLE_ITEM_ROLES, _INPUT_ROLES, AtspiNode

logger = logging.getLogger(__name__)

_MAIN_CHAT_WINDOW_NAMES: frozenset[str] = frozenset({"微信", "wechat", "weixin"})
_NON_VOIP_WINDOW_NAMES: frozenset[str] = frozenset({"朋友圈", "moments"})
_MESSAGES_LIST_NAMES: frozenset[str] = frozenset({"messages", "消息", "消息列表", "chat messages"})
_CHATS_LIST_NAMES: frozenset[str] = frozenset({"chats", "会话", "会话列表", "聊天", "chat list"})
_PURE_LAYOUT_ROLES: frozenset[str] = frozenset(
    {
        "application",
        "frame",
        "window",
        "panel",
        "scroll pane",
        "tool bar",
        "filler",
        "layered pane",
        "split pane",
        "viewport",
        "list",
        "table",
        "tree",
    }
)
_VOIP_TOP_WINDOW_NAME_HINTS: tuple[str, ...] = (
    "voip",
    "语音通话",
    "视频通话",
    "通话窗口",
    "来电",
    "voice call",
    "video call",
    "audio call",
    "通话",
)


def _extract_state_name(st: Any, atspi: Any) -> str:
    """Extract normalized lowercase AT-SPI state name from PyGObject `Atspi.StateType` or test doubles."""
    nick = getattr(st, "value_nick", None)
    if isinstance(nick, str) and nick:
        return nick.strip().lower()
    fn = getattr(atspi, "state_get_name", None)
    if callable(fn):
        name = fn(st)
        if isinstance(name, str) and name:
            return name.strip().lower()
    val_name = getattr(st, "value_name", None) or getattr(st, "name", None)
    if isinstance(val_name, str) and val_name:
        low = val_name.strip().lower()
        for prefix in ("atspi_state_", "state_"):
            if low.startswith(prefix):
                low = low[len(prefix) :]
        return low.replace("_", "-")
    return str(st).strip().lower()


def _is_state_set_visible(states: frozenset[str]) -> bool:
    """Return True if a populated AT-SPI state set represents a visible/showing accessible."""
    if not states:
        return True
    if "invisible" in states or "defunct" in states:
        return False
    return "showing" in states or "visible" in states


class LinuxAtspiBackend:
    """Real Linux AT-SPI2 backend backed by PyGObject (gi.repository.Atspi).

    All async calls are marshalled through a dedicated single-thread executor
    (`wxbox-atspi`) so PyGObject `Atspi.Accessible` pointers never cross OS threads
    and never block the asyncio event loop.
    """

    def __init__(self, *, max_depth: int = 32, max_nodes: int = 15000) -> None:
        self._max_depth = max(1, int(max_depth))
        self._max_nodes = max(1, int(max_nodes))
        self._atspi: Any = None
        self._lock = threading.Lock()
        self._executor_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._last_truncation_warn_at: float = 0.0
        self._truncation_warn_interval_s: float = 60.0

    def _get_executor(self) -> ThreadPoolExecutor:
        if self._executor is not None:
            return self._executor
        with self._executor_lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="wxbox-atspi",
                )
            return self._executor

    def close(self) -> None:
        """Shut down the dedicated AT-SPI worker thread cleanly."""
        with self._executor_lock:
            ex = self._executor
            self._executor = None
        if ex is not None:
            ex.shutdown(wait=False)

    async def async_get_wechat_root(self) -> AtspiNode | None:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._get_executor(), self.get_wechat_root)

    async def async_get_chat_workspace_root(
        self,
        *,
        include_messages: bool = False,
        include_chats_list: bool = True,
        max_depth: int = 32,
        max_nodes: int = 2000,
    ) -> AtspiNode | None:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._get_executor(),
            lambda: self.get_chat_workspace_root(
                include_messages=include_messages,
                include_chats_list=include_chats_list,
                max_depth=max_depth,
                max_nodes=max_nodes,
            ),
        )

    async def async_get_voip_window_root(
        self,
        *,
        max_depth: int = 48,
        max_nodes: int = 1500,
    ) -> AtspiNode | None:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._get_executor(),
            lambda: self.get_voip_window_root(max_depth=max_depth, max_nodes=max_nodes),
        )

    async def async_click_node(self, node: AtspiNode) -> bool:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._get_executor(), self.click_node, node)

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

    def _maybe_warn_truncated(self) -> None:
        now = time.monotonic()
        if (
            self._last_truncation_warn_at <= 0.0
            or (now - self._last_truncation_warn_at) >= self._truncation_warn_interval_s
        ):
            self._last_truncation_warn_at = now
            logger.warning(
                "AT-SPI2 tree snapshot truncated at max_nodes=%d (max_depth=%d); some UI nodes may be omitted",
                self._max_nodes,
                self._max_depth,
            )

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
                root = self._snapshot(app, atspi, depth=0, budget=budget)
                if budget[0] <= 0:
                    self._maybe_warn_truncated()
                return root
            except Exception:
                logger.exception("Failed reading AT-SPI2 desktop tree")
            return None

    def get_voip_window_root(self, *, max_depth: int = 48, max_nodes: int = 1500) -> AtspiNode | None:
        """Shallowly inspect WeChat top-level (`depth=1`) windows and snapshot only VoIP candidates."""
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
                    if not _is_state_set_visible(c_states):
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
                            area = (c_bounds[2] * c_bounds[3]) if c_has_bounds else (1280 * 800)
                            main_window_candidates.append((area, i, child_acc, c_role))
                            continue
                        prio = 0 if any(k in c_name_l for k in _VOIP_TOP_WINDOW_NAME_HINTS) else 2
                        candidate_windows.append((prio, child_acc, c_role))
                    elif c_role in {"dialog", "alert"}:
                        prio = 0 if any(k in c_name_l for k in _VOIP_TOP_WINDOW_NAME_HINTS) else 1
                        candidate_windows.append((prio, child_acc, c_role))
                    elif c_role in {"panel", "filler", "notification", "tool tip"}:
                        prio = 0 if any(k in c_name_l for k in _VOIP_TOP_WINDOW_NAME_HINTS) else 3
                        candidate_windows.append((prio, child_acc, c_role))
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
                        if cand_role in {"panel", "filler", "notification", "tool tip"} and not _is_voip_candidate_subtree(node):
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
        if not name and include_text_and_actions:
            try:
                desc_fn = getattr(acc, "get_description", None)
                if callable(desc_fn):
                    name = desc_fn() or ""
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
                    st_name = _extract_state_name(st, atspi)
                    if st_name:
                        states.add(st_name)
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
        # Prune defunct or hidden subtrees BEFORE recursing into children.
        if _is_state_set_visible(states) and depth < limit_depth and budget[0] > 0:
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

    def get_chat_workspace_root(
        self,
        *,
        include_messages: bool = False,
        include_chats_list: bool = True,
        max_depth: int = 32,
        max_nodes: int = 2000,
    ) -> AtspiNode | None:
        """Pruned AT-SPI2 snapshot for active chat workspace, header verification, and popups.

        Skips hidden top-level windows, prunes all non-showing subtrees, omits large `Messages`
        history bubbles unless `include_messages=True`, and skips `text`/`action` IPC on pure
        layout containers.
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
                budget = [max(1, int(max_nodes))]
                snapped_children: list[AtspiNode] = []
                child_count = app.get_child_count()

                for i in range(child_count):
                    if budget[0] <= 0:
                        break
                    child_acc = app.get_child_at_index(i)
                    if child_acc is None:
                        continue
                    c_role, c_name, _, c_states, _c_bounds, _ = self._read_accessible_meta(
                        child_acc,
                        atspi,
                        include_text_and_actions=False,
                    )
                    if not _is_state_set_visible(c_states):
                        continue
                    c_name_l = c_name.strip().lower()
                    if c_role in {"frame", "window"} and c_name_l in _NON_VOIP_WINDOW_NAMES:
                        continue
                    if c_role in {"frame", "window", "dialog", "alert"} and any(
                        k in c_name_l for k in _VOIP_TOP_WINDOW_NAME_HINTS
                    ):
                        continue
                    snapped_children.append(
                        self._snapshot_workspace(
                            child_acc,
                            atspi,
                            depth=1,
                            budget=budget,
                            max_depth=max(1, int(max_depth)),
                            include_messages=include_messages,
                            include_chats_list=include_chats_list,
                        )
                    )

                if len(snapped_children) >= 2:
                    from wechat_box.ui.locators_chat import _find_voip_subtrees

                    voip_roots = {id(n) for n in _find_voip_subtrees(AtspiNode(role=app_role, children=snapped_children))}
                    if voip_roots:
                        snapped_children = [c for c in snapped_children if id(c) not in voip_roots]

                return AtspiNode(
                    role=app_role,
                    name=app_name,
                    states=app_states,
                    bounds=app_bounds,
                    children=snapped_children,
                    _native=app,
                )
            except Exception:
                logger.exception("Failed reading pruned AT-SPI2 workspace tree")
            return None

    def _snapshot_workspace(
        self,
        acc: Any,
        atspi: Any,
        *,
        depth: int,
        budget: list[int],
        max_depth: int,
        include_messages: bool,
        include_chats_list: bool,
    ) -> AtspiNode:
        budget[0] -= 1
        role, name, _, states, bounds, _ = self._read_accessible_meta(
            acc,
            atspi,
            include_text_and_actions=False,
        )
        name_l = name.strip().lower()
        text = ""
        actions: list[str] = []

        is_visible = _is_state_set_visible(states)
        if is_visible:
            if not name and role not in {
                "application",
                "frame",
                "window",
                "scroll pane",
                "viewport",
                "list",
                "table",
                "tree",
                "split pane",
                "layered pane",
            }:
                try:
                    desc_fn = getattr(acc, "get_description", None)
                    if callable(desc_fn):
                        name = desc_fn() or ""
                        name_l = name.strip().lower()
                except Exception:
                    pass
            need_text = (
                role not in _PURE_LAYOUT_ROLES
                or "editable" in states
                or any(k in name_l for k in ("chat_title", "chat-title", "chat title", "聊天标题", "会话标题"))
            )
            if need_text:
                try:
                    text_iface = acc.get_text_iface()
                    if text_iface is not None:
                        char_count = text_iface.get_character_count()
                        if char_count > 0:
                            text = text_iface.get_text(0, min(char_count, 512)) or ""
                except Exception:
                    text = ""

            need_actions = role in _CLICKABLE_ITEM_ROLES or role in {"button", "toggle button", "tool button"}
            if need_actions:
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

        prune_messages = (
            not include_messages
            and role in {"list", "table", "scroll pane"}
            and name_l in _MESSAGES_LIST_NAMES
        )
        prune_chats = (
            not include_chats_list
            and role in {"list", "table", "scroll pane"}
            and name_l in _CHATS_LIST_NAMES
        )

        children: list[AtspiNode] = []
        if is_visible and not prune_messages and not prune_chats and depth < max_depth and budget[0] > 0:
            try:
                child_count = acc.get_child_count()
                for i in range(child_count):
                    if budget[0] <= 0:
                        break
                    child_acc = acc.get_child_at_index(i)
                    if child_acc is not None:
                        children.append(
                            self._snapshot_workspace(
                                child_acc,
                                atspi,
                                depth=depth + 1,
                                budget=budget,
                                max_depth=max_depth,
                                include_messages=include_messages,
                                include_chats_list=include_chats_list,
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

    _NON_CLICK_ATSPI_ACTIONS: frozenset[str] = frozenset(
        {"setfocus", "focus", "showmenu", "showcontextmenu"}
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
                for preferred in ("click", "press", "activate", "select", "toggle", "dodefault"):
                    for i in range(n_actions):
                        if (act.get_action_name(i) or "").strip().lower() == preferred:
                            return bool(act.do_action(i))
                for i in range(n_actions):
                    aname = (act.get_action_name(i) or "").strip().lower()
                    if aname and aname not in self._NON_CLICK_ATSPI_ACTIONS:
                        return bool(act.do_action(i))
            except Exception:
                logger.debug("AT-SPI native action failed for node %r", node.display_text, exc_info=True)
            return False


async def async_get_wechat_root(backend: AtspiBackend) -> AtspiNode | None:
    """Invoke `get_wechat_root` via the single-thread AT-SPI executor when supported."""
    async_fn = getattr(backend, "async_get_wechat_root", None)
    if callable(async_fn):
        return await async_fn()
    return backend.get_wechat_root()


async def async_get_chat_workspace_root(
    backend: AtspiBackend,
    *,
    include_messages: bool = False,
    include_chats_list: bool = True,
    max_depth: int = 32,
    max_nodes: int = 2000,
) -> AtspiNode | None:
    """Invoke pruned `get_chat_workspace_root` when supported, falling back to `async_get_wechat_root`."""
    async_fn = getattr(backend, "async_get_chat_workspace_root", None)
    if callable(async_fn):
        return await async_fn(
            include_messages=include_messages,
            include_chats_list=include_chats_list,
            max_depth=max_depth,
            max_nodes=max_nodes,
        )
    sync_fn = getattr(backend, "get_chat_workspace_root", None)
    if callable(sync_fn):
        return sync_fn(
            include_messages=include_messages,
            include_chats_list=include_chats_list,
            max_depth=max_depth,
            max_nodes=max_nodes,
        )
    return await async_get_wechat_root(backend)


async def async_get_voip_window_root(
    backend: AtspiBackend,
    *,
    max_depth: int = 48,
    max_nodes: int = 1500,
) -> AtspiNode | None:
    """Invoke `get_voip_window_root` (or `get_wechat_root` fallback) without blocking the event loop."""
    async_fn = getattr(backend, "async_get_voip_window_root", None)
    if callable(async_fn):
        return await async_fn(max_depth=max_depth, max_nodes=max_nodes)
    sync_fn = getattr(backend, "get_voip_window_root", None)
    if callable(sync_fn):
        return sync_fn()
    return backend.get_wechat_root()


async def async_click_node(backend: AtspiBackend, node: AtspiNode) -> bool:
    """Invoke `click_node` via the single-thread AT-SPI executor when supported."""
    async_fn = getattr(backend, "async_click_node", None)
    if callable(async_fn):
        return await async_fn(node)
    return backend.click_node(node)


__all__ = [
    "LinuxAtspiBackend",
    "async_click_node",
    "async_get_chat_workspace_root",
    "async_get_voip_window_root",
    "async_get_wechat_root",
]
