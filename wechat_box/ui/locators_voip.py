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
    "camera",
)

_VOIP_SWITCH_VOICE_LABELS: tuple[str, ...] = (
    "切到语音",
    "切换语音",
    "切换到语音",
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
    }
)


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


_VOIP_PEER_EXCLUDE_SUBSTRINGS: tuple[str, ...] = (
    "语音通话",
    "视频通话",
    "语音聊天",
    "视频聊天",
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
        if any(k in low for k in _VOIP_PEER_EXCLUDE_SUBSTRINGS):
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

    for node in root.iter_descendants(include_self=False):
        if not node.is_visible:
            continue
        if node.role not in {"frame", "window", "dialog", "alert", "panel"}:
            continue
        if find_search_input(node) is not None or find_chat_input_box(node) is not None:
            continue
        if node.role == "panel" and not _has_voip_control_button(node):
            continue
        nl = f"{node.name} {node.text}".strip().lower()
        if any(k in nl for k in ("voip", "语音通话", "视频通话", "通话窗口", "来电", "voice call", "video call")):
            return node

    for cand in top_containers:
        if find_search_input(cand) is not None or find_chat_input_box(cand) is not None:
            continue
        texts = _collect_visible_texts(cand)
        has_timer = any(_VOIP_TIMER_RE.match(t.strip()) for t in texts)
        has_kw = _contains_any(texts, (*_VOIP_INCOMING_KEYWORDS, *_VOIP_DIALING_KEYWORDS))
        if has_timer or has_kw or _has_voip_control_button(cand):
            return cand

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
    switch_voice_btn: AtspiNode | None = None
    top_csd_bottom = 0

    for node in container.iter_descendants():
        if not node.is_visible:
            continue
        if (
            container.has_bounds
            and node.has_bounds
            and bounds[1] <= node.y < (bounds[1] + 48)
            and 0 < node.height <= 44
            and _match_voip_button(node, _VOIP_CSD_TOPBAR_LABELS)
        ):
            top_csd_bottom = max(top_csd_bottom, node.y + node.height)
        if answer_btn is None and _match_voip_button(node, _VOIP_ANSWER_LABELS):
            answer_btn = node
        if reject_btn is None and _match_voip_button(node, _VOIP_REJECT_LABELS):
            reject_btn = node
        if hangup_btn is None and _match_voip_button(node, _VOIP_HANGUP_LABELS):
            hangup_btn = node
        if mute_btn is None and _match_voip_button(node, _VOIP_MUTE_LABELS):
            mute_btn = node
        if switch_voice_btn is None and _match_voip_button(node, _VOIP_SWITCH_VOICE_LABELS):
            switch_voice_btn = node
        if camera_btn is None and _match_voip_button(node, _VOIP_CAMERA_LABELS):
            camera_btn = node

    if camera_btn is None and switch_voice_btn is not None:
        camera_btn = switch_voice_btn

    content_bounds = bounds
    if container.has_bounds and top_csd_bottom > bounds[1] and bounds[3] >= 200:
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
    "find_voip_dial_button",
    "inspect_voip_window",
]
