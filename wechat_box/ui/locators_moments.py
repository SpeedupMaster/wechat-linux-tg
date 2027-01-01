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
_MOMENTS_LIKE_LABELS: frozenset[str] = frozenset({"like", "赞"})
_MOMENTS_UNLIKE_LABELS: frozenset[str] = frozenset({"cancel", "取消"})
_MOMENTS_COMMENT_LABELS: frozenset[str] = frozenset({"comment", "评论"})
_MOMENTS_COMMENTS_ROW_LABELS: frozenset[str] = frozenset({"comments", "评论"})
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


def find_moment_channels_card(
    root: AtspiNode | None,
    *,
    author_name: str = "",
    post_text: str = "",
    channels_author: str = "",
    channels_title: str = "",
) -> tuple[AtspiNode | None, tuple[int, int] | None, tuple[int, int, int, int] | None]:
    """Locate a WeChat Channels (`视频号`) card inside the Moments (`朋友圈`) window.

    Returns `(matched_node, click_coords, viewport_bounds)`.
    """
    mwin = find_moments_window(root)
    if mwin is None:
        return None, None, None

    if mwin.has_bounds:
        vp = (mwin.x, mwin.y + 64, mwin.right, mwin.bottom)
    else:
        vp = (0, 64, 1280, 1000)

    def _clean_hint(s: str) -> str:
        collapsed = " ".join((s or "").split()).strip().lower()
        return collapsed

    ch_title_l = _clean_hint(channels_title)
    ch_author_l = _clean_hint(channels_author)
    post_text_l = _clean_hint(post_text)
    author_l = _clean_hint(author_name)

    def _token_hits(haystack: str, needle: str) -> bool:
        if not haystack or not needle:
            return False
        if needle in haystack:
            return True
        if len(needle) > 12 and needle[:12] in haystack:
            return True
        return False

    def _node_aggregate_text(n: AtspiNode) -> str:
        parts: list[str] = []
        for sub in n.iter_descendants():
            if not sub.is_visible:
                continue
            dt = (sub.display_text or "").strip()
            if dt:
                parts.append(dt)
            if len(parts) >= 24:
                break
        return " ".join(parts).lower()

    scored: list[tuple[int, int, AtspiNode]] = []
    for node in mwin.iter_descendants():
        if node is mwin or not node.is_visible or not node.has_bounds:
            continue
        if node.role in {"frame", "window", "dialog", "application", "scroll bar", "menu bar", "title bar"}:
            continue
        if node.bottom <= vp[1] + 24 or node.y >= vp[3] - 12:
            continue
        if node.width < 80 or node.height < 64:
            continue
        # Skip the entire timeline container list itself
        if node.role in {"list", "scroll pane", "table", "tree"}:
            continue

        agg = _node_aggregate_text(node)
        if not agg:
            continue

        score = 0
        matched_identity = False
        if _token_hits(agg, ch_title_l):
            score += 110
            matched_identity = True
        if _token_hits(agg, ch_author_l):
            score += 80
            matched_identity = True
        if _token_hits(agg, post_text_l):
            score += 65
            matched_identity = True
        has_author = _token_hits(agg, author_l)
        has_ch_marker = ("视频号" in agg) or ("channels" in agg)
        if has_author:
            score += 40
        if has_ch_marker:
            score += 35
        if has_author and has_ch_marker:
            matched_identity = True
        if not matched_identity:
            continue

        # Prefer focused media cards over full-width outer wrappers when scores tie
        if node.role in {"list item", "panel", "push button", "button", "image", "icon"}:
            score += 10
        area = node.width * node.height
        scored.append((score, -area, node))

    if not scored:
        return None, None, vp

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    best_node = scored[0][2]

    # If the best match is a full-width Moments post row, look for a dedicated media card child inside it
    click_node = best_node
    if best_node.width >= 300:
        card_children: list[tuple[int, AtspiNode]] = []
        for sub in best_node.iter_descendants():
            if sub is best_node or not sub.is_visible or not sub.has_bounds:
                continue
            if sub.width < 80 or sub.height < 80:
                continue
            if sub.width >= best_node.width - 16 and sub.height >= best_node.height - 16:
                continue
            vis_top = max(sub.y, vp[1])
            vis_bot = min(sub.bottom, vp[3])
            if (vis_bot - vis_top) < 40:
                continue
            sub_txt = _node_aggregate_text(sub)
            c_score = 20
            if _token_hits(sub_txt, ch_title_l):
                c_score += 80
            if _token_hits(sub_txt, ch_author_l):
                c_score += 60
            if "视频号" in sub_txt or "channels" in sub_txt:
                c_score += 40
            if sub.role in {"panel", "push button", "button", "image", "icon"}:
                c_score += 15
            card_children.append((c_score, sub))
        if card_children:
            card_children.sort(key=lambda item: item[0], reverse=True)
            click_node = card_children[0][1]

    vis_top = max(click_node.y, vp[1] + 4)
    vis_bot = min(click_node.bottom, vp[3] - 4)
    vis_left = max(click_node.x, vp[0] + 4)
    vis_right = min(click_node.right, vp[2] - 4)
    if vis_bot <= vis_top or vis_right <= vis_left:
        return None, None, vp

    if click_node is best_node and click_node.width >= 320:
        # Full-width Moments row without separate media child: target the left-aligned video card cover
        cx = min(vis_right - 24, max(vis_left + 72, click_node.x + max(96, min(200, int(click_node.width * 0.34)))))
        cy = vis_top + max(24, int((vis_bot - vis_top) * 0.56))
    else:
        cx = (vis_left + vis_right) // 2
        cy = (vis_top + vis_bot) // 2

    return click_node, (cx, cy), vp


def _norm_moment_text(s: str) -> str:
    """Normalize text for cross-locale WeChat Moments AT-SPI matching (collapse spaces & thin spaces)."""
    if not s:
        return ""
    cleaned = s.replace("\u2006", " ").replace("\u00a0", " ").replace("\u200b", "")
    return " ".join(cleaned.split()).strip().lower()


def _is_comments_row_item(node: AtspiNode) -> bool:
    lbl = node.display_text.strip().lower()
    return lbl in _MOMENTS_COMMENTS_ROW_LABELS


def _is_remaining_footer_item(node: AtspiNode) -> bool:
    lbl = node.display_text.strip().lower()
    if not lbl:
        return False
    return lbl.startswith("余下") and lbl.endswith("条")


def find_moments_feed_list(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the `[list]` container holding Moments feed `[list item]` rows."""
    mwin = find_moments_window(root)
    if mwin is None:
        return None
    best: tuple[int, AtspiNode] | None = None
    for node in mwin.iter_descendants():
        if not node.is_visible or node.role != "list":
            continue
        name_l = node.name.strip().lower()
        score = 100 if name_l in _MOMENTS_NAV_LABELS else 20
        if node.has_bounds:
            score += min(80, node.height // 10)
        if best is None or score > best[0]:
            best = (score, node)
    return best[1] if best is not None else None


def list_moments_post_items(root: AtspiNode | None) -> list[tuple[AtspiNode, AtspiNode | None]]:
    """Return visible `(post_item, comments_item)` pairs in feed order from the Moments `[list]`."""
    feed = find_moments_feed_list(root)
    if feed is None:
        return []
    pairs: list[tuple[AtspiNode, AtspiNode | None]] = []
    for child in feed.children:
        if not child.is_visible or child.role != "list item":
            continue
        txt = child.display_text.strip()
        if not txt:
            continue
        if _is_comments_row_item(child):
            if pairs and pairs[-1][1] is None:
                pairs[-1] = (pairs[-1][0], child)
            continue
        if _is_remaining_footer_item(child):
            continue
        pairs.append((child, None))
    return pairs


def find_moment_post_item(
    root: AtspiNode | None,
    *,
    author_names: Sequence[str] = (),
    post_text: str = "",
    media_kind: str = "",
    media_count: int = 0,
    share_title: str = "",
    location: str = "",
) -> tuple[AtspiNode | None, AtspiNode | None, str]:
    """Uniquely locate a Moments post `[list item]` and its adjacent `Comments` sibling.

    Returns `(post_item, comments_item, status)` where `status` is `'ok'`, `'not_found'`, or `'ambiguous'`.
    Refuses to guess when multiple rows tie or lack disambiguating text.
    """
    pairs = list_moments_post_items(root)
    if not pairs:
        return None, None, "not_found"

    clean_authors = [_norm_moment_text(a) for a in author_names if _norm_moment_text(a)]
    clean_text = _norm_moment_text(post_text)
    text_lines = [_norm_moment_text(ln) for ln in (post_text or "").splitlines() if len(_norm_moment_text(ln)) >= 2]
    longest_line = max(text_lines, key=len) if text_lines else ""
    first_line = text_lines[0] if text_lines else ""
    clean_share = _norm_moment_text(share_title)
    clean_loc = _norm_moment_text(location)
    mk = (media_kind or "").strip().lower()
    mc = max(0, int(media_count or 0))

    media_tokens: list[str] = []
    if mk == "image" and mc > 0:
        media_tokens.extend([f"contain {mc} image", f"{mc} image", f"包含{mc}张图片", f"{mc}张图片"])
    elif mk == "video":
        media_tokens.extend(["video", "视频"])

    has_content_hints = bool(clean_text or clean_share or clean_loc)
    scored: list[tuple[int, AtspiNode, AtspiNode | None]] = []

    for post_item, comments_item in pairs:
        item_norm = _norm_moment_text(post_item.display_text)
        if not item_norm:
            continue

        score = 0
        author_hit = False
        if clean_authors:
            for a in clean_authors:
                if item_norm.startswith(a + " ") or item_norm == a:
                    score += 70
                    author_hit = True
                    break
                if a in item_norm:
                    score += 45
                    author_hit = True
                    break
            if not author_hit:
                continue

        content_hit = False
        if clean_text:
            if clean_text in item_norm:
                score += 140
                content_hit = True
            else:
                if longest_line and longest_line in item_norm:
                    score += 105
                    content_hit = True
                if first_line and first_line != longest_line and first_line in item_norm:
                    score += 65
                    content_hit = True
                if not content_hit and len(clean_text) >= 12 and clean_text[:12] in item_norm:
                    score += 80
                    content_hit = True

        if clean_share:
            if clean_share in item_norm or (len(clean_share) >= 10 and clean_share[:10] in item_norm):
                score += 100
                content_hit = True

        if clean_loc:
            if clean_loc in item_norm:
                score += 55
                content_hit = True
            else:
                # Handle separator variants (`·` vs space)
                loc_parts = [p for p in clean_loc.replace("·", " ").split() if len(p) >= 2]
                if loc_parts and any(lp in item_norm for lp in loc_parts):
                    score += 35
                    content_hit = True

        if media_tokens and any(tok in item_norm for tok in media_tokens):
            score += 35

        if has_content_hints and not content_hit:
            continue
        if not has_content_hints and not author_hit:
            continue

        scored.append((score, post_item, comments_item))

    if not scored:
        return None, None, "not_found"

    scored.sort(key=lambda tup: tup[0], reverse=True)
    if len(scored) >= 2 and (scored[0][0] - scored[1][0]) < 20:
        return None, None, "ambiguous"

    return scored[0][1], scored[0][2], "ok"


def find_moments_action_popup(
    root: AtspiNode | None,
    *,
    post_bounds: tuple[int, int, int, int] | None = None,
) -> dict[str, AtspiNode | None]:
    """Locate the floating `Like`/`Cancel` + `Comment` (`赞`/`取消` + `评论`) action popup bar.

    Requires the `Comment` button and a horizontally aligned sibling `Like`/`Cancel` button so unrelated
    `Cancel` buttons elsewhere in the window can never match.
    """
    empty: dict[str, AtspiNode | None] = {"like": None, "unlike": None, "comment": None}
    mwin = find_moments_window(root)
    if mwin is None:
        return empty

    comment_btns: list[AtspiNode] = []
    like_btns: list[AtspiNode] = []
    unlike_btns: list[AtspiNode] = []

    for node in mwin.iter_descendants():
        if not node.is_visible or not node.has_bounds:
            continue
        if node.role not in {"push button", "button"}:
            continue
        lbl = node.name.strip().lower() or node.display_text.strip().lower()
        if lbl in _MOMENTS_COMMENT_LABELS:
            comment_btns.append(node)
        elif lbl in _MOMENTS_LIKE_LABELS:
            like_btns.append(node)
        elif lbl in _MOMENTS_UNLIKE_LABELS:
            unlike_btns.append(node)

    if not comment_btns:
        return empty

    for cm in comment_btns:
        if post_bounds is not None:
            post_bottom = post_bounds[1] + post_bounds[3]
            if not (post_bottom - 56 <= cm.center[1] <= post_bottom + 28):
                continue

        matched_like: AtspiNode | None = None
        for btn in like_btns:
            if abs(btn.center[1] - cm.center[1]) <= 12 and btn.right <= cm.x + 8:
                matched_like = btn
                break

        matched_unlike: AtspiNode | None = None
        if matched_like is None:
            for btn in unlike_btns:
                if abs(btn.center[1] - cm.center[1]) <= 12 and btn.right <= cm.x + 8:
                    matched_unlike = btn
                    break

        if matched_like is not None or matched_unlike is not None:
            return {"like": matched_like, "unlike": matched_unlike, "comment": cm}

    return empty


__all__ = [
    "find_chats_nav_button",
    "find_moment_channels_card",
    "find_moment_post_item",
    "find_moments_action_popup",
    "find_moments_camera_button",
    "find_moments_clickable_by_labels",
    "find_moments_composer_input",
    "find_moments_feed_list",
    "find_moments_nav_button",
    "find_moments_refresh_button",
    "find_moments_submit_button",
    "find_moments_window",
    "list_moments_post_items",
]
