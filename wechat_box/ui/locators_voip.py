"""Read-only AT-SPI2 locators for detecting WeChat 1-on-1 incoming call banners/windows."""

from __future__ import annotations

import re
from collections.abc import Sequence

from wechat_box.ui.locators_chat import find_chat_input_box, find_search_input
from wechat_box.ui.models import (
    AtspiNode,
    VoipWindowSnapshot,
    _collect_visible_texts,
    _contains_any,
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
    "邀请你语音聊天",
    "邀请你视频聊天",
    "发来语音通话",
    "发来视频通话",
    "来电",
    "邀請你語音通話",
    "邀請你視訊通話",
    "邀請你視頻通話",
    "邀請你進行語音通話",
    "邀請你進行視訊通話",
    "邀請你進行視頻通話",
    "發來語音通話",
    "發來視訊通話",
    "發來視頻通話",
    "來電",
    "invited you to a voice call",
    "invited you to a video call",
    "invited you to an audio call",
    "invites you to a voice call",
    "invites you to a video call",
    "invites you to an audio call",
    "invites you to voice call",
    "invites you to video call",
    "invites you to audio call",
    "wants to have a voice call",
    "wants to have a video call",
    "is calling you",
    "voice call invitation",
    "video call invitation",
    "audio call invitation",
    "incoming call",
    "incoming voice call",
    "incoming video call",
    "incoming audio call",
)

_VOIP_VIDEO_HINT_KEYWORDS: tuple[str, ...] = (
    "视频通话",
    "视频聊天",
    "邀请你视频",
    "发来视频",
    "視訊通話",
    "視訊聊天",
    "視頻通話",
    "邀請你視訊",
    "邀請你視頻",
    "發來視訊",
    "發來視頻",
    "切到语音",
    "切换语音",
    "切换到语音",
    "切到語音",
    "切換語音",
    "切換到語音",
    "摄像头",
    "开启摄像头",
    "关闭摄像头",
    "攝影機",
    "開啟攝影機",
    "關閉攝影機",
    "video call",
    "invites you to a video call",
    "invited you to a video call",
    "switch to voice",
    "camera",
)

_VOIP_ANSWER_LABELS: tuple[str, ...] = (
    "接受",
    "接听",
    "接聽",
    "视频接听",
    "視頻接聽",
    "視訊接聽",
    "语音接听",
    "語音接聽",
    "切到语音接听",
    "切到語音接聽",
    "切换语音接听",
    "accept",
    "answer",
    "voice answer",
    "accept as voice",
    "answer with voice",
)

_VOIP_REJECT_LABELS: tuple[str, ...] = (
    "拒绝",
    "拒絕",
    "挂断",
    "掛斷",
    "拒接",
    "decline",
    "reject",
    "ignore",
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
        "voice call",
        "video call",
        "audio call",
        "in call",
        "connected",
        "connecting",
        "calling",
        "dialing",
        "ringing",
        "mute",
        "unmute",
        "microphone",
        "mic",
        "speaker",
        "camera",
        "switch to voice",
        "accept",
        "answer",
        "voice answer",
        "decline",
        "reject",
        "ignore",
        "hang up",
        "hangup",
        "end call",
        "cancel",
        "minimize",
        "maximize",
        "close",
        "floating window",
    }
)

_VOIP_ACTION_BTN_ROLES: frozenset[str] = frozenset(
    {
        "push button",
        "button",
        "toggle button",
        "tool button",
        "icon",
    }
)
_VOIP_QML_BOX_ROLES: frozenset[str] = frozenset(
    {
        "panel",
        "filler",
        "image",
        "graphic",
        "canvas",
    }
)
_VOIP_TEXT_CAPTION_ROLES: frozenset[str] = frozenset(
    {
        "label",
        "static",
        "text",
    }
)
_VOIP_ALL_CONTROL_ROLES: frozenset[str] = (
    _VOIP_ACTION_BTN_ROLES | _VOIP_QML_BOX_ROLES | _VOIP_TEXT_CAPTION_ROLES
)


def _extract_voip_control_label(node: AtspiNode) -> str:
    """Return a control's direct text/name or compact Qt6 QML child static/label caption."""
    direct = (node.display_text or node.name).strip()
    if direct:
        return direct
    if node.role not in (_VOIP_ACTION_BTN_ROLES | _VOIP_QML_BOX_ROLES):
        return ""
    if node.has_bounds and (node.width > 240 or node.height > 140):
        return ""
    parts: list[str] = []
    for child in node.iter_descendants(include_self=False):
        if not child.is_visible or child.role not in _VOIP_TEXT_CAPTION_ROLES:
            continue
        ct = (child.display_text or child.name).strip()
        if not ct or len(ct) > 24 or _VOIP_TIMER_RE.match(ct):
            continue
        ct_l = ct.lower()
        if any(k in ct_l for k in (*_VOIP_INCOMING_KEYWORDS, *_VOIP_GROUP_CALL_KEYWORDS)):
            continue
        if ct not in parts:
            parts.append(ct)
            if len(parts) >= 2:
                break
    return " ".join(parts)


def _match_voip_button(node: AtspiNode, labels: Sequence[str]) -> bool:
    if not node.is_visible or "editable" in node.states:
        return False
    if node.role not in _VOIP_ALL_CONTROL_ROLES:
        return False
    if node.role in _VOIP_QML_BOX_ROLES and node.has_bounds and (node.width > 240 or node.height > 150):
        return False

    raw_candidates = (
        node.display_text.strip().lower(),
        node.name.strip().lower(),
        _extract_voip_control_label(node).strip().lower(),
    )
    valid_texts: list[str] = []
    for raw_t in raw_candidates:
        if not raw_t or len(raw_t) > 24 or _VOIP_TIMER_RE.match(raw_t):
            continue
        if any(k in raw_t for k in (*_VOIP_INCOMING_KEYWORDS, *_VOIP_GROUP_CALL_KEYWORDS)):
            return False
        if raw_t not in valid_texts:
            valid_texts.append(raw_t)
    if not valid_texts:
        return False

    for lbl in labels:
        ll = lbl.lower()
        for txt in valid_texts:
            if txt == ll or (len(ll) >= 3 and ll in txt):
                return True
    return False


def _has_icon_only_incoming_pair(container: AtspiNode, bounds: tuple[int, int, int, int]) -> bool:
    """Detect unnamed Qt6 QML `[Reject] [Accept]` circular button pairs in an incoming call banner/window."""
    bx, by, bw, bh = bounds
    raw_cands: list[tuple[int, AtspiNode]] = []
    for node in container.iter_descendants(include_self=False):
        if not node.is_visible or not node.has_bounds or "editable" in node.states:
            continue
        if node.role not in (_VOIP_ACTION_BTN_ROLES | _VOIP_QML_BOX_ROLES):
            continue
        if not (18 <= node.width <= 96 and 18 <= node.height <= 96):
            continue
        ratio = node.width / max(1, node.height)
        if not (0.68 <= ratio <= 1.45):
            continue
        if bh >= 200 and node.y < (by + 44) and node.width <= 36:
            continue
        if _extract_voip_control_label(node):
            continue
        prio = 2 if (node.role in _VOIP_ACTION_BTN_ROLES or bool(node.actions)) else 1
        raw_cands.append((prio, node))

    if len(raw_cands) < 2:
        return False

    raw_cands.sort(key=lambda item: (item[0], -item[1].area), reverse=True)
    deduped: list[AtspiNode] = []
    for _, node in raw_cands:
        cx, cy = node.center
        if any(abs(cx - ex.center[0]) <= 6 and abs(cy - ex.center[1]) <= 6 for ex in deduped):
            continue
        deduped.append(node)

    if len(deduped) < 2:
        return False

    is_tall = bh >= 220
    max_span = max(360, int(bw * 0.85)) if bw > 0 else 480
    for i, n1 in enumerate(deduped):
        for j, n2 in enumerate(deduped):
            if i == j:
                continue
            if n1.center[0] >= n2.center[0] or n1.right + 2 > n2.x:
                continue
            if abs(n1.center[1] - n2.center[1]) > 12:
                continue
            if abs(n1.width - n2.width) > 12 or abs(n1.height - n2.height) > 12:
                continue
            if (n2.center[0] - n1.center[0]) > max_span:
                continue
            if is_tall:
                if n2.center[1] < by + int(bh * 0.42):
                    continue
            elif bw > 0 and n2.center[0] < bx + int(bw * 0.42) and n2.center[1] < by + int(bh * 0.35):
                continue
            return True
    return False


_VOIP_PEER_EXCLUDE_SUBSTRINGS: tuple[str, ...] = (
    "语音通话",
    "视频通话",
    "语音聊天",
    "视频聊天",
    "語音通話",
    "視訊通話",
    "視頻通話",
    "通话窗口",
    "通话中",
    "等待对方",
    "正在呼叫",
    "连接中",
    "通话时长",
    "网络质量",
    "网络不佳",
    "信号不佳",
    "摄像头",
    "麦克风",
    "已静音",
    "取消静音",
    "扬声器",
    "免提",
    "浮窗",
    "切到语音",
    "切换语音",
    "切换到语音",
    "voice call",
    "video call",
    "audio call",
    "waiting for",
    "calling",
    "dialing",
    "ringing",
    "poor network",
    "network quality",
    "microphone",
    "muted",
    "unmuted",
    "speaker",
    "camera",
    "switch to voice",
    "floating",
)

_VOIP_PEER_SUFFIXES: tuple[str, ...] = (
    "邀请你进行语音通话",
    "邀请你进行视频通话",
    "邀请你语音通话",
    "邀请你视频通话",
    "邀请你语音聊天",
    "邀请你视频聊天",
    "发来语音通话",
    "发来视频通话",
    "邀請你進行語音通話",
    "邀請你進行視訊通話",
    "邀請你進行視頻通話",
    "邀請你語音通話",
    "邀請你視訊通話",
    "邀請你視頻通話",
    "發來語音通話",
    "發來視訊通話",
    "發來視頻通話",
    "invites you to a voice call",
    "invites you to a video call",
    "invites you to an audio call",
    "invited you to a voice call",
    "invited you to a video call",
    "invited you to an audio call",
    "wants to have a voice call",
    "wants to have a video call",
    "is calling you",
)


def _extract_voip_peer_name(texts: Sequence[str]) -> str:
    """Extract the remote contact's display name from incoming call window text nodes."""
    for raw in texts:
        txt = raw.strip()
        if not txt:
            continue
        low = txt.lower()
        if low in _VOIP_BOILERPLATE_PHRASES or _VOIP_TIMER_RE.match(txt):
            continue
        for suffix in _VOIP_PEER_SUFFIXES:
            idx = low.find(suffix.lower())
            if idx > 0:
                prefix = txt[:idx].strip(" ：:·-\t")
                if prefix and prefix.lower() not in _VOIP_BOILERPLATE_PHRASES:
                    return prefix
        if any(k in low for k in (*_VOIP_INCOMING_KEYWORDS, *_VOIP_GROUP_CALL_KEYWORDS)):
            continue
        if any(k in low for k in _VOIP_PEER_EXCLUDE_SUBSTRINGS):
            continue
        if 1 <= len(txt) <= 48:
            return txt
    return ""


def _has_voip_control_button(container: AtspiNode) -> bool:
    return any(
        _match_voip_button(n, (*_VOIP_ANSWER_LABELS, *_VOIP_REJECT_LABELS))
        and (
            n.role in (_VOIP_ACTION_BTN_ROLES | _VOIP_TEXT_CAPTION_ROLES)
            or (n.role in _VOIP_QML_BOX_ROLES and n.has_bounds and n.width <= 180 and n.height <= 120)
        )
        for n in container.iter_descendants()
    )


def _synthesize_container_bounds(
    container: AtspiNode,
    fallback_root: AtspiNode,
) -> tuple[int, int, int, int]:
    if container.has_bounds:
        return container.bounds
    min_x = 10**9
    min_y = 10**9
    max_r = -10**9
    max_b = -10**9
    found = False
    for desc in container.iter_descendants(include_self=False):
        if not desc.is_visible or not desc.has_bounds:
            continue
        found = True
        min_x = min(min_x, desc.x)
        min_y = min(min_y, desc.y)
        max_r = max(max_r, desc.right)
        max_b = max(max_b, desc.bottom)
    if found and max_r > min_x and max_b > min_y:
        return (min_x, min_y, max_r - min_x, max_b - min_y)
    if fallback_root.has_bounds:
        return fallback_root.bounds
    return (0, 0, 1280, 800)


def _is_voip_candidate_subtree(container: AtspiNode) -> bool:
    """Return True if `container` is a dedicated incoming-call window/banner (never main chat)."""
    if find_search_input(container) is not None or find_chat_input_box(container) is not None:
        return False
    if _has_voip_control_button(container):
        return True
    texts = _collect_visible_texts(container)
    has_kw = _contains_any(texts, _VOIP_INCOMING_KEYWORDS)
    if container.role in {"panel", "filler", "notification", "tool tip"}:
        if not has_kw:
            return False
        c_bounds = _synthesize_container_bounds(container, container)
        return _has_icon_only_incoming_pair(container, c_bounds)
    return has_kw


def _find_voip_container(root: AtspiNode) -> AtspiNode | None:
    """Locate a dedicated incoming-call window/dialog/banner separate from the main chat workspace."""
    top_containers: list[AtspiNode] = []
    for child in root.children:
        if not child.is_visible:
            continue
        if child.role in {"frame", "window", "dialog", "alert", "panel", "filler", "notification", "tool tip"}:
            top_containers.append(child)

    for node in root.iter_descendants(include_self=False):
        if not node.is_visible:
            continue
        if node.role not in {"frame", "window", "dialog", "alert", "panel", "notification"}:
            continue
        if find_search_input(node) is not None or find_chat_input_box(node) is not None:
            continue
        if node.role in {"panel", "notification"} and not _is_voip_candidate_subtree(node):
            continue
        nl = f"{node.name} {node.text}".strip().lower()
        if any(
            k in nl
            for k in ("voip", "语音通话", "视频通话", "通话窗口", "来电", "voice call", "video call", "audio call")
        ):
            return node

    for cand in top_containers:
        if _is_voip_candidate_subtree(cand):
            return cand

    if _is_voip_candidate_subtree(root):
        return root

    return None


def inspect_voip_window(root: AtspiNode | None) -> VoipWindowSnapshot:
    """Inspect the AT-SPI2 tree for a ringing WeChat incoming-call window/banner.

    Strictly ignores main chat history bubbles so past `Type 50` call records never
    trigger false-positive incoming call notifications.
    """
    if root is None:
        return VoipWindowSnapshot()

    container = _find_voip_container(root)
    if container is None:
        return VoipWindowSnapshot()

    texts = _collect_visible_texts(container)
    has_timer = any(_VOIP_TIMER_RE.match(t.strip()) for t in texts)
    has_answer_btn = any(_match_voip_button(node, _VOIP_ANSWER_LABELS) for node in container.iter_descendants())
    has_incoming_kw = _contains_any(texts, _VOIP_INCOMING_KEYWORDS)

    if not (has_answer_btn or (has_incoming_kw and not has_timer)):
        return VoipWindowSnapshot()

    is_group = _contains_any(texts, _VOIP_GROUP_CALL_KEYWORDS)
    is_video = _contains_any(texts, _VOIP_VIDEO_HINT_KEYWORDS)
    media = "video" if is_video else "voice"

    child_texts: list[str] = []
    for child in container.children:
        child_texts.extend(_collect_visible_texts(child))
    peer_name = _extract_voip_peer_name(child_texts or texts)

    return VoipWindowSnapshot(
        state="ringing_in",
        media=media,
        is_group_call=is_group,
        peer_name=peer_name,
    )


__all__ = [
    "_find_voip_container",
    "_has_voip_control_button",
    "_is_voip_candidate_subtree",
    "inspect_voip_window",
]
