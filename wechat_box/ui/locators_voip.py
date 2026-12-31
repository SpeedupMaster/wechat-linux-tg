"""AT-SPI2 locators for WeChat 1-on-1 VoIP call windows and buttons."""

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

_VOIP_DIALING_KEYWORDS: tuple[str, ...] = (
    "正在等待对方接受邀请",
    "等待对方接受邀请",
    "等待对方接听",
    "正在等待對方接受邀請",
    "等待對方接受邀請",
    "等待對方接聽",
    "正在呼叫",
    "呼叫中",
    "连接中",
    "正在连接",
    "連線中",
    "正在連線",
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

_VOIP_PRIMARY_ANSWER_LABELS: tuple[str, ...] = (
    "接受",
    "接听",
    "接聽",
    "视频接听",
    "視頻接聽",
    "視訊接聽",
    "accept",
    "answer",
)

_VOIP_SECONDARY_ANSWER_LABELS: tuple[str, ...] = (
    "语音接听",
    "語音接聽",
    "切到语音接听",
    "切到語音接聽",
    "切换语音接听",
    "voice answer",
    "accept as voice",
    "answer with voice",
)

_VOIP_ANSWER_LABELS: tuple[str, ...] = (
    *_VOIP_PRIMARY_ANSWER_LABELS,
    *_VOIP_SECONDARY_ANSWER_LABELS,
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

_VOIP_HANGUP_LABELS: tuple[str, ...] = (
    "挂断",
    "掛斷",
    "取消",
    "取消通话",
    "取消通話",
    "结束通话",
    "結束通話",
    "离开通话",
    "離開通話",
    "hang up",
    "hangup",
    "end call",
    "cancel",
)

_VOIP_MUTE_LABELS: tuple[str, ...] = (
    "静音",
    "靜音",
    "取消静音",
    "取消靜音",
    "麦克风",
    "麥克風",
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
    "攝影機",
    "开启摄像头",
    "关闭摄像头",
    "開啟攝影機",
    "關閉攝影機",
    "camera",
)

_VOIP_SWITCH_VOICE_LABELS: tuple[str, ...] = (
    "切到语音",
    "切到語音",
    "切换语音",
    "切换到语音",
    "切換語音",
    "切換到語音",
    "切换语音通话",
    "切换到语音通话",
    "switch to voice",
)

_VOIP_CSD_TOPBAR_LABELS: tuple[str, ...] = (
    "最小化",
    "最大化",
    "关闭",
    "浮窗",
    "缩小",
    "minimize",
    "maximize",
    "close",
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
    """Return a VoIP control's direct text/name or compact Qt6 QML child static/label caption."""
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
        if any(k in ct_l for k in (*_VOIP_INCOMING_KEYWORDS, *_VOIP_DIALING_KEYWORDS, *_VOIP_GROUP_CALL_KEYWORDS)):
            continue
        if ct not in parts:
            parts.append(ct)
            if len(parts) >= 2:
                break
    return " ".join(parts)


def find_voip_dial_button(root: AtspiNode | None, *, media: str = "voice") -> AtspiNode | None:
    """Locate the 1-on-1 '语音聊天' or '视频聊天' trigger button in the right-hand chat pane."""
    if root is None:
        return None
    target_labels = _VOIP_VIDEO_DIAL_LABELS if media == "video" else _VOIP_VOICE_DIAL_LABELS
    dial_roles = _VOIP_ACTION_BTN_ROLES | _VOIP_TEXT_CAPTION_ROLES | {"menu item", "panel", "filler"}
    candidates: list[tuple[int, AtspiNode]] = []
    for node in root.iter_descendants():
        if not node.is_visible or "editable" in node.states:
            continue
        if node.role not in dial_roles:
            continue
        if node.role in {"panel", "filler"} and (
            not node.has_bounds or node.width > 180 or node.height > 64
        ):
            continue
        if node.has_bounds and node.x < 300:
            continue
        eff_lbl = _extract_voip_control_label(node)
        combined = f"{node.name} {node.text} {eff_lbl}".strip().lower()
        if not combined:
            continue
        if any(excl in combined for excl in _VOIP_DIAL_EXCLUDE_KEYWORDS):
            continue
        disp = (node.display_text or eff_lbl).strip().lower()
        if any(disp == lbl or lbl in combined for lbl in target_labels):
            role_score = 10 if node.role in _VOIP_ACTION_BTN_ROLES else 5
            pos_score = 5 if (node.has_bounds and (node.y <= 130 or node.y >= 440)) else 0
            candidates.append((role_score + pos_score, node))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _score_voip_button(
    node: AtspiNode,
    labels: Sequence[str],
    *,
    bonus: int = 0,
) -> int:
    if not node.is_visible or "editable" in node.states:
        return 0
    if node.role not in _VOIP_ALL_CONTROL_ROLES:
        return 0
    if node.role in _VOIP_QML_BOX_ROLES and node.has_bounds and (node.width > 240 or node.height > 150):
        return 0

    raw_candidates = (
        node.display_text.strip().lower(),
        node.name.strip().lower(),
        _extract_voip_control_label(node).strip().lower(),
    )
    valid_texts: list[str] = []
    for raw_t in raw_candidates:
        if not raw_t or len(raw_t) > 24 or _VOIP_TIMER_RE.match(raw_t):
            continue
        if any(k in raw_t for k in (*_VOIP_INCOMING_KEYWORDS, *_VOIP_DIALING_KEYWORDS, *_VOIP_GROUP_CALL_KEYWORDS)):
            return 0
        if raw_t not in valid_texts:
            valid_texts.append(raw_t)
    if not valid_texts:
        return 0

    best_match = 0
    for lbl in labels:
        ll = lbl.lower()
        for txt in valid_texts:
            if txt == ll:
                best_match = max(best_match, 30)
            elif len(ll) >= 3 and ll in txt:
                best_match = max(best_match, 15)
    if best_match <= 0:
        return 0

    if node.role in _VOIP_ACTION_BTN_ROLES or bool(node.actions):
        role_score = 20
    elif node.role in _VOIP_QML_BOX_ROLES:
        role_score = 12
    else:
        role_score = 6
    return best_match + role_score + bonus


def _match_voip_button(node: AtspiNode, labels: Sequence[str]) -> bool:
    return _score_voip_button(node, labels) > 0


def _resolve_voip_clickable_target(node: AtspiNode, container: AtspiNode) -> AtspiNode:
    """Resolve a Qt6 QML caption-below-circle or tall column wrapper to its circular button target."""
    if node.role in _VOIP_TEXT_CAPTION_ROLES and not node.actions and node.has_bounds:
        best_circle: AtspiNode | None = None
        best_key: tuple[int, int, int] = (-1, -10**9, -10**9)
        for cand in container.iter_descendants(include_self=False):
            if cand is node or not cand.is_visible or not cand.has_bounds:
                continue
            if cand.role not in (_VOIP_ACTION_BTN_ROLES | _VOIP_QML_BOX_ROLES):
                continue
            if not (18 <= cand.width <= 108 and 18 <= cand.height <= 108):
                continue
            ratio = cand.width / max(1, cand.height)
            if not (0.65 <= ratio <= 1.55):
                continue
            if cand.y >= node.y:
                continue
            v_gap = node.y - cand.bottom
            if not (-8 <= v_gap <= 36):
                continue
            if abs(cand.center[0] - node.center[0]) > max(26, cand.width // 2):
                continue
            is_actionable = 1 if (cand.role in _VOIP_ACTION_BTN_ROLES or bool(cand.actions)) else 0
            key = (is_actionable, -abs(v_gap), -cand.area)
            if best_circle is None or key > best_key:
                best_circle = cand
                best_key = key
        if best_circle is not None:
            return AtspiNode(
                role=best_circle.role,
                name=best_circle.name or node.display_text,
                text=best_circle.text or node.text,
                states=best_circle.states,
                bounds=best_circle.bounds,
                actions=list(best_circle.actions or node.actions),
                children=best_circle.children,
                _native=best_circle._native if best_circle._native is not None else node._native,
            )

    if (
        node.role in (_VOIP_QML_BOX_ROLES | _VOIP_ACTION_BTN_ROLES)
        and node.has_bounds
        and node.height >= 72
        and node.height >= int(node.width * 1.25)
    ):
        upper_icons: list[tuple[int, int, AtspiNode]] = []
        for cand in node.iter_descendants(include_self=False):
            if not cand.is_visible or not cand.has_bounds:
                continue
            if cand.role not in (_VOIP_ACTION_BTN_ROLES | _VOIP_QML_BOX_ROLES):
                continue
            if not (18 <= cand.width <= 108 and 18 <= cand.height <= 108):
                continue
            ratio = cand.width / max(1, cand.height)
            if not (0.68 <= ratio <= 1.45):
                continue
            if cand.y <= node.y + 18 and cand.bottom < node.bottom - 10:
                prio = 1 if (cand.role in _VOIP_ACTION_BTN_ROLES or bool(cand.actions)) else 0
                upper_icons.append((prio, cand.area, cand))
        if upper_icons:
            upper_icons.sort(key=lambda item: (item[0], item[1]), reverse=True)
            icon_node = upper_icons[0][2]
            lbl = node.name or _extract_voip_control_label(node)
            return AtspiNode(
                role=icon_node.role,
                name=icon_node.name or lbl,
                text=icon_node.text or node.text,
                states=icon_node.states,
                bounds=icon_node.bounds,
                actions=list(icon_node.actions or node.actions),
                children=icon_node.children,
                _native=icon_node._native if icon_node._native is not None else node._native,
            )

    return node


def _find_icon_only_incoming_pair(
    container: AtspiNode,
    bounds: tuple[int, int, int, int],
) -> tuple[AtspiNode | None, AtspiNode | None]:
    """Locate unnamed Qt6 QML `[Reject] [Accept]` circular button pairs in an incoming call banner/window."""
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
        return None, None

    raw_cands.sort(key=lambda item: (item[0], -item[1].area), reverse=True)
    deduped: list[tuple[int, AtspiNode]] = []
    for prio, node in raw_cands:
        cx, cy = node.center
        if any(abs(cx - ex.center[0]) <= 6 and abs(cy - ex.center[1]) <= 6 for _, ex in deduped):
            continue
        deduped.append((prio, node))

    if len(deduped) < 2:
        return None, None

    best_pair: tuple[AtspiNode, AtspiNode] | None = None
    best_score: tuple[int, int, int] = (-1, -10**9, -10**9)
    is_tall = bh >= 220
    max_span = max(360, int(bw * 0.85)) if bw > 0 else 480

    for i, (p1, n1) in enumerate(deduped):
        for j, (p2, n2) in enumerate(deduped):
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
            pos_metric = n2.center[1] if is_tall else n2.center[0]
            score = (p1 + p2, pos_metric, -abs(n1.center[1] - n2.center[1]))
            if best_pair is None or score > best_score:
                best_pair = (n1, n2)
                best_score = score

    if best_pair is None:
        return None, None
    return best_pair[0], best_pair[1]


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
    """Extract the remote contact's display name from VoIP window text nodes."""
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
        if any(k in low for k in (*_VOIP_INCOMING_KEYWORDS, *_VOIP_DIALING_KEYWORDS, *_VOIP_GROUP_CALL_KEYWORDS)):
            continue
        if any(k in low for k in _VOIP_PEER_EXCLUDE_SUBSTRINGS):
            continue
        if 1 <= len(txt) <= 48:
            return txt
    return ""


def _has_voip_control_button(container: AtspiNode) -> bool:
    return any(
        _match_voip_button(n, (*_VOIP_ANSWER_LABELS, *_VOIP_REJECT_LABELS, *_VOIP_HANGUP_LABELS))
        and (
            n.role in (_VOIP_ACTION_BTN_ROLES | _VOIP_TEXT_CAPTION_ROLES)
            or (n.role in _VOIP_QML_BOX_ROLES and n.has_bounds and n.width <= 180 and n.height <= 120)
        )
        for n in container.iter_descendants()
    )


def _is_voip_candidate_subtree(container: AtspiNode) -> bool:
    """Return True if `container` is a dedicated VoIP window or incoming-call banner (never main chat)."""
    if find_search_input(container) is not None or find_chat_input_box(container) is not None:
        return False
    if _has_voip_control_button(container):
        return True
    texts = _collect_visible_texts(container)
    has_timer = any(_VOIP_TIMER_RE.match(t.strip()) for t in texts)
    has_kw = _contains_any(texts, (*_VOIP_INCOMING_KEYWORDS, *_VOIP_DIALING_KEYWORDS))
    if container.role in {"panel", "filler", "notification", "tool tip"}:
        if not has_kw:
            return False
        c_bounds, _ = _synthesize_container_bounds(container, container)
        return _find_icon_only_incoming_pair(container, c_bounds)[1] is not None
    return has_timer or has_kw


def _synthesize_container_bounds(
    container: AtspiNode,
    fallback_root: AtspiNode,
) -> tuple[tuple[int, int, int, int], bool]:
    """Return `(bounds, has_real_bounds)` for `container`, synthesizing union bounds when Qt6 top frame is `(0,0,0,0)`."""
    if container.has_bounds:
        return container.bounds, True
    min_x = 10**9
    min_y = 10**9
    max_r = -10**9
    max_b = -10**9
    found = False
    for desc in container.iter_descendants(include_self=False):
        if not desc.is_visible or not desc.has_bounds:
            continue
        found = True
        if desc.x < min_x:
            min_x = desc.x
        if desc.y < min_y:
            min_y = desc.y
        if desc.right > max_r:
            max_r = desc.right
        if desc.bottom > max_b:
            max_b = desc.bottom
    if found and max_r > min_x and max_b > min_y:
        return (min_x, min_y, max_r - min_x, max_b - min_y), True
    if fallback_root.has_bounds:
        return fallback_root.bounds, False
    return (0, 0, 1280, 800), False


def _find_voip_container(root: AtspiNode) -> AtspiNode | None:
    """Locate a dedicated VoIP window/dialog/banner separate from the main chat workspace."""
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
    bounds, has_real_bounds = _synthesize_container_bounds(container, root)

    best_answer: tuple[int, AtspiNode | None] = (0, None)
    best_reject: tuple[int, AtspiNode | None] = (0, None)
    best_hangup: tuple[int, AtspiNode | None] = (0, None)
    best_mute: tuple[int, AtspiNode | None] = (0, None)
    best_camera: tuple[int, AtspiNode | None] = (0, None)
    best_switch_voice: tuple[int, AtspiNode | None] = (0, None)
    top_csd_bottom = 0

    for node in container.iter_descendants():
        if not node.is_visible:
            continue
        if (
            has_real_bounds
            and node.has_bounds
            and bounds[1] <= node.y < (bounds[1] + 48)
            and 0 < node.height <= 44
            and _match_voip_button(node, _VOIP_CSD_TOPBAR_LABELS)
        ):
            top_csd_bottom = max(top_csd_bottom, node.y + node.height)

        ans_score = max(
            _score_voip_button(node, _VOIP_PRIMARY_ANSWER_LABELS, bonus=25),
            _score_voip_button(node, _VOIP_SECONDARY_ANSWER_LABELS, bonus=0),
        )
        if ans_score > best_answer[0]:
            best_answer = (ans_score, node)

        rej_score = _score_voip_button(node, _VOIP_REJECT_LABELS)
        if rej_score > best_reject[0]:
            best_reject = (rej_score, node)

        hup_score = _score_voip_button(node, _VOIP_HANGUP_LABELS)
        if hup_score > best_hangup[0]:
            best_hangup = (hup_score, node)

        mute_score = _score_voip_button(node, _VOIP_MUTE_LABELS)
        if mute_score > best_mute[0]:
            best_mute = (mute_score, node)

        sw_score = _score_voip_button(node, _VOIP_SWITCH_VOICE_LABELS)
        if sw_score > best_switch_voice[0]:
            best_switch_voice = (sw_score, node)

        cam_score = _score_voip_button(node, _VOIP_CAMERA_LABELS)
        if cam_score > best_camera[0]:
            best_camera = (cam_score, node)

    answer_btn = _resolve_voip_clickable_target(best_answer[1], container) if best_answer[1] is not None else None
    reject_btn = _resolve_voip_clickable_target(best_reject[1], container) if best_reject[1] is not None else None
    hangup_btn = _resolve_voip_clickable_target(best_hangup[1], container) if best_hangup[1] is not None else None
    mute_btn = _resolve_voip_clickable_target(best_mute[1], container) if best_mute[1] is not None else None
    switch_voice_btn = (
        _resolve_voip_clickable_target(best_switch_voice[1], container)
        if best_switch_voice[1] is not None
        else None
    )
    camera_btn = _resolve_voip_clickable_target(best_camera[1], container) if best_camera[1] is not None else None

    if camera_btn is None and switch_voice_btn is not None:
        camera_btn = switch_voice_btn

    content_bounds = bounds
    if has_real_bounds and top_csd_bottom > bounds[1] and bounds[3] >= 200:
        crop_top = min(48, top_csd_bottom - bounds[1])
        crop_top += crop_top % 2
        if bounds[3] - crop_top >= 128:
            content_bounds = (bounds[0], bounds[1] + crop_top, bounds[2], bounds[3] - crop_top)

    duration_text = ""
    for t in texts:
        ts = t.strip()
        if _VOIP_TIMER_RE.match(ts):
            duration_text = ts
            break

    is_group = _contains_any(texts, _VOIP_GROUP_CALL_KEYWORDS)
    is_video = (
        _contains_any(texts, _VOIP_VIDEO_HINT_KEYWORDS)
        or camera_btn is not None
        or switch_voice_btn is not None
    )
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

    if state == "ringing_in" and answer_btn is None:
        pair_reject, pair_accept = _find_icon_only_incoming_pair(container, bounds)
        if pair_accept is not None:
            answer_btn = pair_accept
        if reject_btn is None and pair_reject is not None:
            reject_btn = pair_reject

    if reject_btn is None:
        reject_btn = hangup_btn
    if hangup_btn is None:
        hangup_btn = reject_btn

    child_texts: list[str] = []
    for child in container.children:
        child_texts.extend(_collect_visible_texts(child))
    peer_name = _extract_voip_peer_name(child_texts or texts)
    return VoipWindowSnapshot(
        state=state,
        media=media,
        is_group_call=is_group,
        peer_name=peer_name,
        duration_text=duration_text,
        window_bounds=bounds,
        content_bounds=content_bounds,
        answer_button=answer_btn,
        reject_button=reject_btn,
        hangup_button=hangup_btn,
        mute_button=mute_btn,
        camera_button=camera_btn,
        switch_voice_button=switch_voice_btn,
    )


__all__ = [
    "_find_voip_container",
    "_has_voip_control_button",
    "_is_voip_candidate_subtree",
    "find_voip_dial_button",
    "inspect_voip_window",
]
