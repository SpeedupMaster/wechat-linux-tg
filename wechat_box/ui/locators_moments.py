"""AT-SPI2 locators for WeChat 4.x Moments (朋友圈) windows and composer controls."""

from __future__ import annotations

from collections.abc import Sequence

from wechat_box.ui.models import _CLICKABLE_ITEM_ROLES, _INPUT_ROLES, AtspiNode

_MOMENTS_NAV_LABELS: frozenset[str] = frozenset({"朋友圈", "moments"})
_CHATS_NAV_LABELS: frozenset[str] = frozenset({"微信", "聊天", "wechat", "weixin", "chats"})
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
    "post moment",
    "share photo",
    "create post",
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
    """Locate the top-bar Camera / Post entry button in the Moments window."""
    mwin = find_moments_window(root) or root
    if mwin is None:
        return None, None

    win_y = mwin.y if mwin.has_bounds else 0
    win_x = mwin.x if mwin.has_bounds else 0
    win_w = mwin.width if mwin.has_bounds else 0
    max_top_y = win_y + 130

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
            if not node.has_bounds or node.y <= win_y + 90:
                best_top_post = node

    if best_top_post is not None:
        return best_top_post, (best_top_post.center if best_top_post.has_bounds else None)

    refresh_btn = find_moments_refresh_button(mwin)
    if refresh_btn is not None and refresh_btn.has_bounds:
        siblings: list[tuple[int, AtspiNode]] = []
        for node in mwin.iter_descendants():
            if node is refresh_btn or not node.is_visible or not node.has_bounds:
                continue
            if node.role not in {"push button", "button", "icon"}:
                continue
            if node.display_text.strip().lower() in _MOMENTS_WINDOW_CTRL_EXCLUDES:
                continue
            if abs(node.center[1] - refresh_btn.center[1]) <= 24 and node.x >= refresh_btn.right - 4:
                if win_w > 0 and node.x > win_x + win_w - 110:
                    continue
                siblings.append((node.x, node))
        if siblings:
            siblings.sort(key=lambda pair: pair[0])
            chosen = siblings[0][1]
            return chosen, chosen.center

    if mwin is not root and mwin.has_bounds and mwin.width >= 360 and mwin.height >= 400:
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
        if any(
            k in combined
            for k in (
                "想法",
                "这一刻",
                "发表",
                "朋友圈",
                "说点什么",
                "moment",
                "thought",
                "say something",
                "what's on your mind",
                "share your thoughts",
            )
        ):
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


__all__ = [
    "find_chats_nav_button",
    "find_moments_camera_button",
    "find_moments_clickable_by_labels",
    "find_moments_composer_input",
    "find_moments_nav_button",
    "find_moments_refresh_button",
    "find_moments_submit_button",
    "find_moments_window",
]
