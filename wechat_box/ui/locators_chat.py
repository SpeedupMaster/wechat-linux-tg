"""AT-SPI2 locators for WeChat login, main chat workspace, payments, bubbles, voice, and friends."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from wechat_box.ui.models import (
    _CLICKABLE_ITEM_ROLES,
    _INPUT_ROLES,
    _STANDALONE_GROUP_COUNT_RE,
    AtspiNode,
    _collect_visible_texts,
    _contains_any,
    child_in_chat_pane,
    extract_group_title_count,
    normalize_chat_title,
)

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
    "请在手机端确认",
    "请在手机确认",
    "手机确认登录",
    "手机确认",
    "等待手机确认",
    "扫描成功",
    "已扫码",
    "正在登录",
    "登录中",
    "confirm on phone",
    "confirm on your phone",
    "confirm on mobile",
    "confirm on your mobile",
    "confirm login",
    "logging in",
    "waiting for confirmation",
    "scan successful",
)

_QR_LOGIN_KEYWORDS: tuple[str, ...] = (
    "扫码登录",
    "二维码",
    "二维码已失效",
    "进入微信",
    "切换账号",
    "刷新二维码",
    "微信登录",
    "重新登录",
    "log in",
    "scan to log in",
    "transfer files only",
    "enter wechat",
    "enter weixin",
    "weixin login",
    "wechat login",
    "switch account",
    "scan qr",
    "qr code",
    "qr code expired",
)

_QR_EXPIRED_KEYWORDS: tuple[str, ...] = (
    "二维码已失效",
    "二维码已过期",
    "已失效",
    "已过期",
    "刷新二维码",
    "qr code expired",
    "expired",
)

_QR_REFRESH_LABELS: tuple[str, ...] = (
    "刷新二维码",
    "点击刷新",
    "重新获取",
    "刷新",
    "refresh qr",
    "refresh",
    "reload",
)

_RELOGIN_BUTTON_LABELS: tuple[str, ...] = (
    "进入微信",
    "登录",
    "重新登录",
    "enter wechat",
    "enter weixin",
    "log in",
    "re-login",
    "login",
)

_SWITCH_ACCOUNT_LABELS: tuple[str, ...] = (
    "切换账号",
    "switch account",
)

_CONFIRM_CANCEL_LABELS: tuple[str, ...] = (
    "取消登录",
    "取消",
    "cancel",
    "cancel login",
)

_KICKED_LOGOUT_KEYWORDS: tuple[str, ...] = (
    "另一台电脑登录",
    "另一台电脑上登录",
    "另一台设备登录",
    "另一台设备上登录",
    "另一台電腦登入",
    "另一台電腦上登入",
    "另一台裝置登入",
    "另一台裝置上登入",
    "其他设备登录",
    "其他设备上登录",
    "其他电脑登录",
    "其他电脑上登录",
    "其他裝置登入",
    "其他電腦登入",
    "已在别处登录",
    "在别处登录",
    "已在別處登入",
    "在別處登入",
    "logged in on another",
    "signed in on another",
)

_KICKED_OTHER_DEVICE_RE = re.compile(
    r"(?:"
    r"\b(?:log(?:ged|ging)?\s+in|sign(?:ed|ing)?\s+in|logged\s+out|signed\s+out)\b.*\banother\s+(?:device|computer|desktop|pc|mac|windows|linux)\b"
    r"|"
    r"\banother\s+(?:device|computer|desktop|pc|mac|windows|linux)\b.*\b(?:log(?:ged|ging)?\s+in|sign(?:ed|ing)?\s+in|logged\s+out|signed\s+out)\b"
    r"|"
    r"(?:另一台电脑|另一台设备|另一台電腦|另一台裝置|其他设备|其他电脑|其他裝置|其他電腦).*(?:登录|登入|下线|下線)"
    r"|"
    r"(?:登录|登入|下线|下線).*(?:另一台电脑|另一台设备|另一台電腦|另一台裝置|其他设备|其他电脑|其他裝置|其他電腦)"
    r")",
    re.IGNORECASE,
)


def _matches_kicked_logout_texts(texts: Sequence[str]) -> bool:
    """Return True iff visible texts describe an account takeover / login on another device."""
    if _contains_any(texts, _KICKED_LOGOUT_KEYWORDS):
        return True
    return any(_KICKED_OTHER_DEVICE_RE.search(t) is not None for t in texts)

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
        "unmaximize",
        "restore",
        "close",
        "pin",
        "unpin",
        "sticky on top",
        "unsticky",
        "voice call",
        "audio call",
        "video call",
        "search chat history",
        "search messages",
        "chat info",
        "chat details",
        "group info",
        "more",
    }
)

_WINDOW_CONTROL_LABELS: frozenset[str] = frozenset(
    {
        "最小化",
        "最大化",
        "还原",
        "关闭",
        "置顶",
        "取消置顶",
        "minimize",
        "maximize",
        "unmaximize",
        "restore",
        "close",
        "pin",
        "unpin",
    }
)

_BACKGROUND_MAIN_LIST_NAMES: frozenset[str] = frozenset(
    {
        "chats",
        "会话",
        "会话列表",
        "聊天",
        "chat list",
        "messages",
        "消息",
        "消息列表",
        "chat messages",
    }
)

_CHATS_SESSION_LIST_NAMES: frozenset[str] = frozenset(
    {
        "chats",
        "会话",
        "会话列表",
        "聊天",
        "chat list",
    }
)

_SEARCH_SECTION_HEADERS: frozenset[str] = frozenset(
    {
        "联系人",
        "群聊",
        "聊天记录",
        "公众号",
        "服务号",
        "订阅号",
        "功能",
        "小程序",
        "小游戏",
        "更多",
        "最近使用",
        "最常使用",
        "网络查找",
        "搜一搜",
        "contacts",
        "group chats",
        "groups",
        "chat history",
        "official accounts",
        "service accounts",
        "subscription accounts",
        "features",
        "mini programs",
        "mini games",
        "more",
        "recently used",
        "top hits",
        "most used",
        "search",
        "weixin search",
        "wechat search",
        "web search",
        "search web",
        "search network",
        "network search",
        "online search",
        "search more",
        "look up",
        "channels",
        "articles",
        "top stories",
        "inquiries",
        "ai search",
    }
)

_CONTACT_SEARCH_SECTIONS: frozenset[str] = frozenset(
    {
        "联系人",
        "群聊",
        "公众号",
        "服务号",
        "订阅号",
        "功能",
        "最近使用",
        "最常使用",
        "contacts",
        "group chats",
        "groups",
        "official accounts",
        "service accounts",
        "subscription accounts",
        "features",
        "recently used",
        "top hits",
        "most used",
    }
)

_NON_CONTACT_SEARCH_SECTIONS: frozenset[str] = frozenset(
    {
        "聊天记录",
        "网络查找",
        "搜一搜",
        "小程序",
        "小游戏",
        "chat history",
        "search",
        "weixin search",
        "wechat search",
        "web search",
        "search web",
        "search network",
        "network search",
        "online search",
        "search more",
        "look up",
        "mini programs",
        "mini games",
        "channels",
        "articles",
        "top stories",
        "inquiries",
        "ai search",
    }
)

_NON_CONTACT_SEARCH_ITEM_PREFIXES: tuple[str, ...] = (
    "搜一搜",
    "网络查找",
    "查找微信号",
    "查找手机",
    "更多联系人",
    "更多群聊",
    "更多聊天记录",
    "更多公众号",
    "search web",
    "search network",
    "search weixin",
    "search wechat",
    "search articles",
    "search official",
    "search mini",
    "search moments",
    "search channels",
    "search for ",
    'search "',
    "search '",
    "search “",
    "search:",
    "weixin search",
    "wechat search",
    "network search",
    "online search",
    "web search",
    "look up ",
    "find weixin",
    "find wechat",
    "find mobile",
    "find phone",
    "find contact",
    "add friend",
    "more contacts",
    "more group chats",
    "more chat history",
    "more official accounts",
    "more features",
    "more mini programs",
    "more channels",
    "more articles",
)

_NON_CONTACT_SEARCH_SUBTITLE_HINTS: tuple[str, ...] = (
    "相关聊天记录",
    "相关的聊天记录",
    "条聊天记录",
    "条相关",
    "related chat history",
    "related messages",
    "related chat",
    "chat history",
    "搜一搜",
    "网络查找",
    "文章、公众号",
    "search web",
    "web search",
    "search weixin",
    "search wechat",
    "weixin search",
    "wechat search",
    "network search",
    "online search",
    "search articles",
    "search official accounts",
    "official accounts, mini programs",
    "articles, official",
    "search mini programs",
    "search moments",
    "search channels",
    "search stickers",
    "more results",
)

_VOICE_SEND_KEYWORDS: tuple[str, ...] = (
    "按住说话",
    "发送语音",
    "语音消息",
    "发语音",
    "发语音消息",
    "语音条",
    "录制语音",
    "录制语音消息",
    "录语音",
    "点击说话",
    "单击说话",
    "hold to talk",
    "send voice",
    "voice message",
    "voice note",
    "send audio",
    "audio message",
    "record voice",
    "record audio",
    "push to talk",
    "click to talk",
)

_VOICE_STANDALONE_BUTTON_LABELS: frozenset[str] = frozenset(
    {
        "语音",
        "说话",
        "麦克风",
        "话筒",
        "voice",
        "microphone",
        "mic",
        "talk",
    }
)

_VOICE_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "语音聊天",
    "视频聊天",
    "语音通话",
    "视频通话",
    "语音输入",
    "语音转文字",
    "转文字",
    "收起文字",
    "voice call",
    "audio call",
    "video call",
    "voice input",
    "audio to text",
    "voice to text",
    "speech to text",
    "dictation",
)

_VOICE_RECORDING_CANCEL_LABELS: frozenset[str] = frozenset(
    {
        "取消",
        "取消发送",
        "取消录制",
        "cancel",
        "discard",
        "×",
        "✕",
    }
)

_VOICE_RECORDING_FINISH_LABELS: frozenset[str] = frozenset(
    {
        "完成",
        "发送",
        "发送(s)",
        "发送（s）",
        "发送语音",
        "done",
        "send",
        "send(s)",
        "send (s)",
        "send voice",
    }
)

_PAYMENT_UNSUPPORTED_KEYWORDS: tuple[str, ...] = (
    "请在手机上查看",
    "请在手机端",
    "请使用手机微信",
    "当前版本暂不支持",
    "暂不支持在电脑",
    "手机微信查看",
    "view on phone",
    "view on your phone",
    "check on your phone",
    "check on phone",
    "open on your phone",
    "please view on phone",
    "received a red packet",
    "not supported on",
    "only available on mobile",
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
    "already received",
    "already claimed",
    "received",
    "accepted",
    "deposited",
    "refunded",
    "returned",
    "all claimed",
    "red packet has been claimed",
    "red packet expired",
    "too slow",
    "expired",
)

_TRANSFER_ACTION_LABELS: tuple[str, ...] = (
    "确认收款",
    "收款",
    "立即收款",
    "confirm receipt",
    "accept transfer",
    "receive",
    "accept",
)

_RED_PACKET_ACTION_LABELS: tuple[str, ...] = (
    "开",
    "開",
    "拆红包",
    "拆开",
    "open",
    "open red packet",
    "claim",
)

_REVOKE_MENU_LABELS: tuple[str, ...] = ("撤回", "revoke", "recall")
_COMPOSER_TOOLBAR_BUTTON_LABELS: frozenset[str] = frozenset(
    {
        "语音聊天",
        "视频聊天",
        "语音通话",
        "视频通话",
        "按住说话",
        "发送语音",
        "表情",
        "发送文件",
        "截图",
        "聊天记录",
        "发送",
        "发送(s)",
        "voice call",
        "audio call",
        "video call",
        "hold to talk",
        "emoji",
        "stickers",
        "send file",
        "screenshot",
        "chat history",
        "send",
        "send(s)",
    }
)

_CONTACTS_NAV_LABELS: frozenset[str] = frozenset({"通讯录", "联系人", "contacts"})
_NEW_FRIENDS_LABELS: frozenset[str] = frozenset({"新的朋友", "新朋友", "new friends"})
_FRIEND_ACCEPT_BTN_LABELS: tuple[str, ...] = (
    "接受",
    "前往验证",
    "通过验证",
    "通过",
    "accept",
    "verify",
    "go to verify",
    "pass verification",
    "agree",
)
_FRIEND_ALREADY_LABELS: tuple[str, ...] = (
    "已添加",
    "已过期",
    "已拒绝",
    "等待验证",
    "added",
    "expired",
    "rejected",
    "declined",
    "awaiting verification",
    "pending",
)
_FRIEND_CONFIRM_BTN_LABELS: frozenset[str] = frozenset({"确定", "完成", "通过", "done", "ok", "confirm"})

_FILE_CHOOSER_HINTS: tuple[str, ...] = (
    "打开",
    "选择文件",
    "选择图片",
    "选择视频",
    "open",
    "choose file",
    "select file",
    "file chooser",
)

_EXIT_CONFIRM_KEYWORDS: tuple[str, ...] = (
    "是否退出微信",
    "确认退出微信",
    "确定退出微信",
    "确定要退出微信",
    "是否要退出微信",
    "是否退出登录",
    "确认退出登录",
    "确定退出登录",
    "退出登录后，将无法接收新消息",
    "退出登录后将无法接收新消息",
    "quit wechat?",
    "exit wechat?",
    "quit weixin?",
    "exit weixin?",
    "are you sure you want to quit wechat",
    "are you sure you want to exit wechat",
    "are you sure you want to quit weixin",
    "are you sure you want to exit weixin",
    "won't be notified of any new messages after logging out",
    "will not be notified of any new messages after logging out",
    "after logging out. log out?",
)

_EXIT_CANCEL_LABELS: frozenset[str] = frozenset({"取消", "否", "cancel", "no"})
_MAIN_WINDOW_NAMES: frozenset[str] = frozenset({"微信", "wechat", "weixin"})
_MOMENTS_WINDOW_NAMES: frozenset[str] = frozenset({"朋友圈", "moments"})
_VOIP_WINDOW_HINTS: tuple[str, ...] = (
    "voip",
    "语音通话",
    "视频通话",
    "语音聊天",
    "视频聊天",
    "通话窗口",
    "来电",
    "voice call",
    "video call",
    "通话",
)
_VOIP_TIMER_TEXT_RE = re.compile(r"^(?:\d{1,2}:)?\d{2}:\d{2}$")
_VOIP_STRICT_STATUS_HINTS: tuple[str, ...] = (
    "邀请你语音通话",
    "邀请你视频通话",
    "邀请你进行语音通话",
    "邀请你进行视频通话",
    "发来语音通话",
    "发来视频通话",
    "正在等待对方接受邀请",
    "等待对方接受邀请",
    "等待对方接听",
    "正在呼叫",
    "invited you to a voice call",
    "invited you to a video call",
    "incoming voice call",
    "incoming video call",
)
_VOIP_STRICT_BUTTON_LABELS: frozenset[str] = frozenset(
    {
        "挂断",
        "拒接",
        "静音",
        "取消静音",
        "切到语音",
        "切换语音",
        "切换到语音",
        "切换语音通话",
        "切换到语音通话",
        "开启摄像头",
        "关闭摄像头",
        "语音接听",
        "视频接听",
        "取消通话",
        "结束通话",
        "离开通话",
        "hang up",
        "hangup",
        "end call",
        "decline",
        "mute",
        "unmute",
        "switch to voice",
    }
)


def _is_standalone_voip_window(node: AtspiNode) -> bool:
    """Return True iff `node` is a standalone VoIP window/dialog separate from the main chat workspace."""
    if not node.is_visible or node.role not in {"frame", "window", "dialog", "alert"}:
        return False
    # Any window containing an editable text/search input (main chat, friend remark, file chooser) is NOT VoIP.
    for desc in node.iter_descendants(include_self=True):
        if desc.is_visible and (desc.role in _INPUT_ROLES or "editable" in desc.states):
            return False

    texts = _collect_visible_texts(node)
    if (
        _contains_any(texts, _EXIT_CONFIRM_KEYWORDS)
        or _contains_any(texts, _SIGNED_OUT_KEYWORDS)
        or _matches_kicked_logout_texts(texts)
        or _contains_any(texts, _PAYMENT_UNSUPPORTED_KEYWORDS)
        or _contains_any(texts, _PAYMENT_ALREADY_DONE_KEYWORDS)
    ):
        return False

    nl = f"{node.name} {node.text}".strip().lower()
    if any(k in nl for k in _VOIP_WINDOW_HINTS):
        return True
    if any(_VOIP_TIMER_TEXT_RE.match(t.strip()) for t in texts):
        return True
    if _contains_any(texts, _VOIP_STRICT_STATUS_HINTS):
        return True
    for desc in node.iter_descendants(include_self=False):
        if not desc.is_visible:
            continue
        if desc.role in {"push button", "button", "toggle button"}:
            if desc.display_text.strip().lower() in _VOIP_STRICT_BUTTON_LABELS:
                return True
    return False


def _find_voip_subtrees(root: AtspiNode | None) -> list[AtspiNode]:
    """Return all standalone VoIP top-level/child window containers inside `root`."""
    if root is None:
        return []
    found: list[AtspiNode] = []
    seen_ids: set[int] = set()
    for node in root.iter_descendants(include_self=False):
        if id(node) in seen_ids or not node.is_visible:
            continue
        if node.role not in {"frame", "window", "dialog", "alert"}:
            continue
        if _is_standalone_voip_window(node):
            found.append(node)
            for desc in node.iter_descendants(include_self=True):
                seen_ids.add(id(desc))
    return found


def _collect_voip_excluded_ids(root: AtspiNode | None) -> frozenset[int]:
    """Collect Python object IDs of all nodes belonging to standalone VoIP call windows."""
    subtrees = _find_voip_subtrees(root)
    if not subtrees:
        return frozenset()
    excluded: set[int] = set()
    for sub in subtrees:
        for desc in sub.iter_descendants(include_self=True):
            excluded.add(id(desc))
    return frozenset(excluded)
_PREVIEW_WINDOW_NAME_HINTS: tuple[str, ...] = (
    "图片查看",
    "视频播放",
    "图片预览",
    "视频预览",
    "视频号",
    "预览",
    "查看图片",
    "image viewer",
    "media viewer",
    "photo viewer",
    "video player",
    "channels",
    "preview",
)
_PREVIEW_CONTROL_LABELS: tuple[str, ...] = (
    "查看原图",
    "另存为",
    "放大",
    "缩小",
    "旋转",
    "提取文字",
    "view full image",
    "original image",
    "save as",
    "zoom in",
    "zoom out",
    "rotate",
)


def detect_exit_confirm_dialog(root: AtspiNode | None) -> bool:
    """Return True if WeChat's '是否退出微信' quit-confirmation prompt is visible."""
    if root is None:
        return False
    texts = _collect_visible_texts(root)
    if _contains_any(texts, _EXIT_CONFIRM_KEYWORDS):
        return True

    for node in root.iter_descendants(include_self=True):
        if not node.is_visible or node.role not in {"dialog", "alert", "frame", "window"}:
            continue
        if _has_main_workspace_markers(node):
            continue
        sub_texts = _collect_visible_texts(node)
        if not sub_texts:
            continue
        if _contains_any(sub_texts, _SIGNED_OUT_KEYWORDS) or _matches_kicked_logout_texts(sub_texts):
            continue
        if _contains_any(sub_texts, _EXIT_CONFIRM_KEYWORDS):
            return True
        has_quit_phrase = any(
            "退出微信" in t
            or "退出登录" in t
            or "quit wechat" in t.lower()
            or "exit wechat" in t.lower()
            or "quit weixin" in t.lower()
            or "exit weixin" in t.lower()
            or "log out?" in t.lower()
            or "logout?" in t.lower()
            or "logging out" in t.lower()
            for t in sub_texts
        )
        if has_quit_phrase:
            has_cancel = any(
                child.is_visible
                and child.role in {"push button", "button", "label"}
                and child.display_text.strip().lower() in _EXIT_CANCEL_LABELS
                for child in node.iter_descendants(include_self=False)
            )
            if has_cancel:
                return True
    return False


def is_context_menu_open(root: AtspiNode | None) -> bool:
    """Return True iff a visible popup/context menu (`popup menu` / `menu`) is open."""
    if root is None:
        return False
    for node in root.iter_descendants(include_self=False):
        if not node.is_visible or node.role not in {"popup menu", "menu"}:
            continue
        if node.has_bounds:
            return True
        if any(
            child.is_visible
            and child.role in {"menu item", "push button", "button", "list item", "label", "static", "text"}
            for child in node.iter_descendants(include_self=False)
        ):
            return True
    return False


def is_search_overlay_active(root: AtspiNode | None) -> bool:
    """Return True iff the left search input is focused or a search results overlay is open."""
    if root is None:
        return False
    search_box = find_search_input(root)
    if search_box is not None and "focused" in search_box.states:
        return True
    if find_search_candidates(root):
        return True
    for node in root.iter_descendants(include_self=False):
        if not node.is_visible:
            continue
        cname = node.name.strip().lower()
        if cname in _BACKGROUND_MAIN_LIST_NAMES:
            continue
        if node.role in {"list", "menu", "popup menu", "table", "tree", "panel"} and any(
            k in cname for k in ("search", "搜索", "result", "结果", "candidate", "候选")
        ):
            return True
    return False


def _is_main_chat_top_window(node: AtspiNode) -> bool:
    if node.role not in {"frame", "window"}:
        return False
    name_l = node.name.strip().lower()
    if name_l not in _MAIN_WINDOW_NAMES:
        return False
    if not node.has_bounds:
        return True
    return node.width >= 650 and node.height >= 480


def _is_window_active_or_focused(node: AtspiNode) -> bool:
    """Return True if top-level window `node` or any visible descendant holds `active` or `focused` state."""
    if not node.is_visible:
        return False
    if "active" in node.states or "focused" in node.states:
        return True
    for desc in node.iter_descendants(include_self=False):
        if desc.is_visible and ("focused" in desc.states or "active" in desc.states):
            return True
    return False


def _has_main_workspace_markers(node: AtspiNode) -> bool:
    """Return True if `node` contains main chat workspace controls (Chats/Messages lists, search, or composer)."""
    for desc in node.iter_descendants(include_self=False):
        if not desc.is_visible:
            continue
        if desc.role in {"list", "table", "scroll pane", "panel"} and desc.name.strip().lower() in _BACKGROUND_MAIN_LIST_NAMES:
            return True
        if (desc.role in _INPUT_ROLES or "editable" in desc.states) and desc.has_bounds:
            return True
    return False


def find_media_preview_window(root: AtspiNode | None) -> AtspiNode | None:
    """Return the active standalone media preview/viewer window (never main chat, Moments, or VoIP), or None."""
    if root is None:
        return None
    if detect_exit_confirm_dialog(root) or detect_file_chooser_dialog(root):
        return None

    top_candidates: list[AtspiNode] = []
    if root.role == "application":
        top_candidates = [c for c in root.children if c.is_visible and c.role in {"frame", "window", "dialog"}]
    elif _is_main_chat_top_window(root):
        top_candidates = [
            c
            for c in root.iter_descendants(include_self=False)
            if c.is_visible and c.role in {"frame", "window", "dialog"}
        ]
    elif root.is_visible and root.role in {"frame", "window", "dialog"}:
        top_candidates = [root]

    voip_ids = _collect_voip_excluded_ids(root)
    non_voip_tops = [w for w in top_candidates if id(w) not in voip_ids]
    main_windows = [w for w in non_voip_tops if _is_main_chat_top_window(w)]
    main_primary: AtspiNode | None = None
    if main_windows:
        main_primary = max(
            main_windows,
            key=lambda w: (
                1 if _has_main_workspace_markers(w) else 0,
                (w.width * w.height) if w.has_bounds else 0,
            ),
        )

    any_top_active = any(_is_window_active_or_focused(w) for w in non_voip_tops)
    for win in non_voip_tops:
        if win is main_primary:
            continue
        wname_l = win.name.strip().lower()
        if wname_l in _MOMENTS_WINDOW_NAMES or any(k in wname_l for k in _VOIP_WINDOW_HINTS):
            continue
        if any_top_active and not _is_window_active_or_focused(win):
            continue
        if any(h in wname_l for h in _PREVIEW_WINDOW_NAME_HINTS):
            return win
        for desc in win.iter_descendants(include_self=False):
            if not desc.is_visible:
                continue
            lbl = desc.display_text.strip().lower()
            if lbl and any(lbl == ctl or ctl in lbl for ctl in _PREVIEW_CONTROL_LABELS):
                return win
        if win.role in {"frame", "window"} and _is_window_active_or_focused(win) and main_primary is not None:
            return win

    return None


def is_media_preview_window_open(root: AtspiNode | None) -> bool:
    """Return True iff an active/focused separate media preview/viewer window is open."""
    return find_media_preview_window(root) is not None


_PREVIEW_ORIGINAL_PRIMARY_HINTS: tuple[str, ...] = (
    "查看原图",
    "查看原圖",
    "檢視原圖",
    "view full image",
    "full image",
    "view original image",
    "view original",
    "original image",
    "hd image",
    "原图",
    "原圖",
)
_PREVIEW_ORIGINAL_SECONDARY_HINTS: tuple[str, ...] = (
    "下载",
    "下載",
    "download",
)
_PREVIEW_ORIGINAL_STANDALONE_RE = re.compile(r"^(?:original|hd)(?:\s*[\(（][^\)）]*[\)）])?$", re.IGNORECASE)
_PREVIEW_TOOLBAR_EXCLUDE_LABELS: frozenset[str] = frozenset(
    {
        "original image size",
        "actual size",
        "actual image size",
        "1:1",
        "实际大小",
        "實際大小",
        "原始大小",
        "原始尺寸",
        "原图大小",
        "原圖大小",
        "原图尺寸",
        "原圖尺寸",
        "pin",
        "previous",
        "next",
        "preview",
        "shrink",
        "zoom",
        "zoom in",
        "zoom out",
        "rotate",
        "edit",
        "translate",
        "extract text",
        "save",
        "save as",
        "另存为",
        "另存為",
        "保存",
        "放大",
        "缩小",
        "旋转",
        "编辑",
        "翻译",
        "提取文字",
        "上一张",
        "下一张",
        "预览",
        "缩略图",
    }
)
_PREVIEW_BUTTON_PREFERRED_ROLES: frozenset[str] = frozenset(
    {"push button", "button", "toggle button", "tool button", "menu item", "icon", "link"}
)
_PREVIEW_BUTTON_FALLBACK_ROLES: frozenset[str] = frozenset(
    {"label", "static", "text", "list item", "panel", "filler"}
)


def _extract_preview_control_label(node: AtspiNode) -> str:
    """Return a preview control's direct text/name, falling back to compact QML child static/label text."""
    direct = (node.display_text or node.name).strip()
    if direct:
        return direct
    if node.role not in (_PREVIEW_BUTTON_PREFERRED_ROLES | {"panel"}):
        return ""
    if node.has_bounds and (node.width > 360 or node.height > 80):
        return ""
    parts: list[str] = []
    for child in node.iter_descendants(include_self=False):
        if not child.is_visible or child.role not in {"label", "static", "text"}:
            continue
        ct = (child.display_text or child.name).strip()
        if ct and len(ct) <= 40 and ct not in parts:
            parts.append(ct)
            if len(parts) >= 2:
                break
    return " ".join(parts)


def find_media_preview_original_button(root: AtspiNode | None) -> AtspiNode | None:
    """Locate the '查看原图' (e.g. '查看原图 (1.1M)' / 'Full image (158K)') or '下载' control inside the preview window."""
    preview_win = find_media_preview_window(root)
    if preview_win is None:
        return None

    scored: list[tuple[int, AtspiNode]] = []
    for node in preview_win.iter_descendants(include_self=False):
        if not node.is_visible:
            continue
        if node.role not in _PREVIEW_BUTTON_PREFERRED_ROLES and node.role not in _PREVIEW_BUTTON_FALLBACK_ROLES:
            continue
        if node.role in {"panel", "filler"}:
            if not node.has_bounds or node.width > 360 or node.height > 80:
                continue
        if node.has_bounds:
            # Never match top X11 window-control exclusion zone (y < 36) or compact top-toolbar icon strip
            if node.center[1] < 36:
                continue
            if (
                preview_win.has_bounds
                and preview_win.height >= 240
                and (node.center[1] - preview_win.y) < 38
                and node.width <= 44
                and node.height <= 36
            ):
                continue

        eff_label = _extract_preview_control_label(node)
        txt_l = eff_label.strip().lower()
        name_l = node.name.strip().lower()
        combined = txt_l if (not name_l or name_l == txt_l) else f"{name_l} {txt_l}".strip()
        if not combined:
            continue
        first_line = (txt_l or combined).splitlines()[0].strip()
        if (
            first_line in _WINDOW_CONTROL_LABELS
            or first_line in _PREVIEW_TOOLBAR_EXCLUDE_LABELS
            or "original image size" in combined
            or "actual image size" in combined
            or "另存为" in combined
            or "另存為" in combined
            or "save as" in combined
        ):
            continue

        tier_score = 0
        if any(txt_l == h or name_l == h for h in _PREVIEW_ORIGINAL_PRIMARY_HINTS):
            tier_score = 300
        elif _PREVIEW_ORIGINAL_STANDALONE_RE.match(first_line):
            tier_score = 260
        elif any(h in combined for h in _PREVIEW_ORIGINAL_PRIMARY_HINTS):
            tier_score = 240
        elif any(txt_l == h or name_l == h for h in _PREVIEW_ORIGINAL_SECONDARY_HINTS):
            tier_score = 160
        elif any(h in combined for h in _PREVIEW_ORIGINAL_SECONDARY_HINTS):
            tier_score = 120

        if tier_score <= 0:
            continue
        if node.role in _PREVIEW_BUTTON_PREFERRED_ROLES:
            tier_score += 30
        if node.has_bounds:
            tier_score += 10
        scored.append((tier_score, node))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def inspect_media_preview_controls(root: AtspiNode | None) -> list[str]:
    """Return a bounded, sanitized list of short UI control labels inside the open media preview window."""
    preview_win = find_media_preview_window(root)
    if preview_win is None:
        return []
    labels: list[str] = []
    allowed_roles = _PREVIEW_BUTTON_PREFERRED_ROLES | {"label", "static", "text"}
    for node in preview_win.iter_descendants(include_self=False):
        if not node.is_visible or node.role not in allowed_roles:
            continue
        raw_lbl = _extract_preview_control_label(node)
        lbl = raw_lbl.splitlines()[0].strip() if raw_lbl else ""
        if not lbl or len(lbl) > 32 or lbl in labels:
            continue
        labels.append(lbl)
        if len(labels) >= 28:
            break
    return labels


def classify_ui_window_context(root: AtspiNode | None) -> str:
    """Return a sanitized non-PII window/overlay classification label for Escape guards & audit logs.

    Prioritizes active/focused top-level windows so an inactive background Moments (`朋友圈`) or stale
    viewer window never overrides the currently focused main chat window.
    """
    if root is None:
        return "unknown"
    if detect_exit_confirm_dialog(root):
        return "exit_confirm_dialog"
    if detect_file_chooser_dialog(root):
        return "file_chooser_dialog"
    if is_context_menu_open(root):
        return "context_menu"
    if find_forward_picker_dialog(root) is not None:
        return "modal_dialog"
    if is_media_preview_window_open(root):
        return "media_preview_window"

    voip_ids = _collect_voip_excluded_ids(root)
    top_nodes = root.children if root.role == "application" else [root]
    visible_top_windows = [
        n
        for n in top_nodes
        if n.is_visible and n.role in {"frame", "window", "dialog", "alert"} and id(n) not in voip_ids
    ]
    any_top_active = any(_is_window_active_or_focused(w) for w in visible_top_windows)

    search_scopes = (
        [w for w in visible_top_windows if _is_window_active_or_focused(w)]
        if any_top_active
        else visible_top_windows or [root]
    )
    for scope in search_scopes:
        if scope.role in {"dialog", "alert"}:
            return "modal_dialog"
        for node in scope.iter_descendants(include_self=False):
            if id(node) in voip_ids:
                continue
            if node.is_visible and node.role in {"dialog", "alert"}:
                return "modal_dialog"

    for scope in search_scopes:
        if is_search_overlay_active(scope):
            return "search_overlay"

    for node in search_scopes:
        if node.role in {"frame", "window"} and node.name.strip().lower() in _MOMENTS_WINDOW_NAMES:
            return "moments_window"
    return "main_window"


def detect_file_chooser_dialog(root: AtspiNode | None) -> bool:
    """Return True if an active file-chooser dialog or path prompt is visible in the AT-SPI tree."""
    if root is None:
        return False
    for node in root.iter_descendants(include_self=False):
        if not node.is_visible:
            continue
        if node.role == "file chooser":
            return True
        combined = f"{node.name} {node.text}".strip().lower()
        if node.role in {"dialog", "alert"}:
            if any(h in combined for h in _FILE_CHOOSER_HINTS):
                return True
            # Generic dialog containing an entry/location input or Open/Cancel buttons
            texts = _collect_visible_texts(node)
            if _contains_any(texts, _FILE_CHOOSER_HINTS):
                return True
        elif node.role in {"frame", "window"} and any(h in combined for h in _FILE_CHOOSER_HINTS):
            return True
    return False


def _iter_logout_notice_scopes(root: AtspiNode) -> list[AtspiNode]:
    """Return candidate containers that may host a sign-out or kicked-login notice.

    When the main chat workspace is visible, inspect only non-workspace dialogs/alerts
    or separate non-workspace windows so inline banners (e.g. 'You are on a call on
    another device.') and chat/Moments content never spoof a logout. When no main
    workspace is present (e.g. post-logout login card), inspect `root`.
    """
    if not _has_main_workspace_markers(root):
        return [root]

    voip_ids = _collect_voip_excluded_ids(root)
    scopes: list[AtspiNode] = []
    for node in root.iter_descendants(include_self=False):
        if not node.is_visible or id(node) in voip_ids:
            continue
        if node.role not in {"dialog", "alert", "frame", "window"}:
            continue
        if node.role in {"frame", "window"} and node.name.strip().lower() in _MOMENTS_WINDOW_NAMES:
            continue
        if _has_main_workspace_markers(node):
            continue
        scopes.append(node)
    return scopes


def detect_logout_reason(root: AtspiNode | None) -> str:
    """Detect whether a sign-out or another-device takeover dialog is visible.

    Returns `'kicked'`, `'signed_out'`, or `''`.
    """
    if root is None:
        return ""
    texts: list[str] = []
    for scope in _iter_logout_notice_scopes(root):
        texts.extend(_collect_visible_texts(scope))
    if not texts:
        return ""
    if _matches_kicked_logout_texts(texts):
        return "kicked"
    if _contains_any(texts, _SIGNED_OUT_KEYWORDS):
        return "signed_out"
    return ""


def find_logout_notice_dismiss_button(root: AtspiNode | None) -> AtspiNode | None:
    """Locate a modal confirmation button ('确定' / 'OK') on a WeChat sign-out alert dialog."""
    if root is None:
        return None
    for scope in _iter_logout_notice_scopes(root):
        for node in scope.iter_descendants():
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

    has_search = find_search_input(root) is not None
    has_chat_input = find_chat_input_box(root) is not None
    has_send_btn = find_send_button(root) is not None
    nav_markers = ("聊天", "通讯录", "chats", "contacts")
    nav_hits = sum(1 for kw in nav_markers if _contains_any(texts, (kw,)))
    if has_chat_input or has_send_btn or (has_search and nav_hits >= 1) or nav_hits >= 2:
        return "online"

    if _contains_any(texts, _QR_LOGIN_KEYWORDS):
        return "qr_ready"

    for node in root.iter_descendants():
        if node.role == "push button" and node.display_text.lower() in _RELOGIN_BUTTON_LABELS:
            return "qr_ready"

    return "offline"


def _find_login_window_bounds(root: AtspiNode) -> tuple[int, int, int, int] | None:
    """Locate the compact top-level WeChat login window bounds (e.g. ~280x370), if present."""
    candidates: list[tuple[int, tuple[int, int, int, int]]] = []
    for node in root.iter_descendants(include_self=True):
        if not node.is_visible or not node.has_bounds:
            continue
        if node.role not in {"frame", "window", "dialog"}:
            continue
        if 180 <= node.width <= 640 and 200 <= node.height <= 760:
            name_l = node.name.strip().lower()
            prio = 0 if name_l in _MAIN_WINDOW_NAMES else 1
            candidates.append((prio, node.bounds))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1][2] * item[1][3]))
    return candidates[0][1]


def find_relogin_or_qr_target(root: AtspiNode) -> dict[str, Any]:
    """Locate '进入微信'/'登录'/'切换账号' button coordinates, QR region bounds, login card bounds, and expired refresh."""
    relogin_btn: AtspiNode | None = None
    relogin_btn_fallback: AtspiNode | None = None
    switch_btn: AtspiNode | None = None
    switch_btn_fallback: AtspiNode | None = None
    refresh_btn: AtspiNode | None = None
    cancel_btn: AtspiNode | None = None
    qr_node: AtspiNode | None = None
    qr_expired = False

    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        label_l = node.display_text.lower()
        if label_l and any(k in label_l for k in _QR_EXPIRED_KEYWORDS):
            qr_expired = True
        if node.role in {"push button", "button", "link", "toggle button"}:
            if any(lbl == label_l or lbl in label_l for lbl in _SWITCH_ACCOUNT_LABELS):
                if switch_btn is None:
                    switch_btn = node
            elif any(lbl == label_l or lbl in label_l for lbl in _QR_REFRESH_LABELS):
                if refresh_btn is None:
                    refresh_btn = node
            elif label_l in _CONFIRM_CANCEL_LABELS:
                if cancel_btn is None:
                    cancel_btn = node
            elif (
                label_l in _RELOGIN_BUTTON_LABELS
                or (
                    not any(k in label_l for k in ("scan", "扫码", "二维码"))
                    and any(lbl in label_l for lbl in _RELOGIN_BUTTON_LABELS)
                )
            ):
                if relogin_btn is None:
                    relogin_btn = node
        elif node.has_bounds and label_l:
            # Qt6 WeChat 4.x may expose clickable 'Switch Account' / 'Log In' links as label/panel nodes.
            if switch_btn_fallback is None and label_l in _SWITCH_ACCOUNT_LABELS:
                switch_btn_fallback = node
            elif (
                relogin_btn_fallback is None
                and label_l in _RELOGIN_BUTTON_LABELS
                and 40 <= node.width <= 360
                and 18 <= node.height <= 80
            ):
                relogin_btn_fallback = node
        if qr_node is None and node.has_bounds:
            # Guard against thin text labels like "QR code expired" (e.g. 190x24) or huge containers.
            aspect = node.width / max(1, node.height)
            is_qr_dims = 80 <= node.width <= 460 and 80 <= node.height <= 460 and 0.7 <= aspect <= 1.4
            is_qr_named = is_qr_dims and any(k in label_l for k in ("二维码", "qr", "qrcode"))
            is_qr_shape = (
                node.role in {"image", "icon", "canvas", "graphic"}
                and 100 <= node.width <= 420
                and 100 <= node.height <= 420
                and 0.8 <= aspect <= 1.25
            )
            if is_qr_named or is_qr_shape:
                qr_node = node

    if relogin_btn is None:
        relogin_btn = relogin_btn_fallback
    if switch_btn is None:
        switch_btn = switch_btn_fallback

    switch_center = switch_btn.center if (switch_btn and switch_btn.has_bounds) else None
    window_bounds = _find_login_window_bounds(root)

    if relogin_btn is not None:
        return {
            "kind": "relogin_button",
            "label": relogin_btn.display_text,
            "bounds": relogin_btn.bounds if relogin_btn.has_bounds else None,
            "center": relogin_btn.center if relogin_btn.has_bounds else None,
            "node": relogin_btn,
            "switch_button": switch_btn,
            "switch_account_center": switch_center,
            "cancel_button": cancel_btn,
            "window_bounds": window_bounds,
            "qr_expired": qr_expired,
            "refresh_button": refresh_btn,
        }

    if qr_node is not None:
        return {
            "kind": "qr_region",
            "label": qr_node.display_text or "qr",
            "bounds": qr_node.bounds,
            "center": qr_node.center,
            "node": qr_node,
            "switch_button": switch_btn,
            "switch_account_center": switch_center,
            "cancel_button": cancel_btn,
            "window_bounds": window_bounds,
            "qr_expired": qr_expired,
            "refresh_button": refresh_btn,
        }

    return {
        "kind": "none",
        "label": "",
        "bounds": None,
        "center": None,
        "node": None,
        "switch_button": switch_btn,
        "switch_account_center": switch_center,
        "cancel_button": cancel_btn,
        "window_bounds": window_bounds,
        "qr_expired": qr_expired,
        "refresh_button": refresh_btn,
    }


def find_search_input(root: AtspiNode) -> AtspiNode | None:
    """Locate the left/top search input box in WeChat's main window (never a popup Search browser)."""
    main_win = _resolve_main_workspace_frame(root)
    root_x = main_win.x if main_win.has_bounds else 0
    root_y = main_win.y if main_win.has_bounds else 0

    def _scan(scope: AtspiNode) -> AtspiNode | None:
        named_any: AtspiNode | None = None
        fallback: AtspiNode | None = None
        for node in scope.iter_descendants():
            if not node.is_visible or not node.has_bounds:
                continue
            if node.role not in _INPUT_ROLES and "editable" not in node.states:
                continue
            in_left_top = node.x < (root_x + 420) and node.y < (root_y + 160)
            label_l = f"{node.name} {node.text}".lower()
            if "搜索" in label_l or "search" in label_l:
                if in_left_top:
                    return node
                if named_any is None:
                    named_any = node
            if fallback is None and in_left_top:
                fallback = node
        return named_any or fallback

    found = _scan(main_win)
    if found is not None or main_win is root:
        return found
    return _scan(root)


def is_non_contact_search_item(label: str, search_term: str = "") -> bool:
    """Return True if a search dropdown item is a Web Search (`搜一搜`) or Chat History (`聊天记录`) row."""
    raw = (label or "").strip()
    if not raw:
        return True
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return True
    first_l = lines[0].lower()
    first_hdr = first_l.rstrip(":：").strip()
    if first_hdr in _SEARCH_SECTION_HEADERS or first_hdr in _WINDOW_CONTROL_LABELS:
        return True
    if any(first_l.startswith(pfx) for pfx in _NON_CONTACT_SEARCH_ITEM_PREFIXES):
        return True
    term_l = (search_term or "").strip().lower()
    if first_l.startswith("search ") and not (term_l and term_l.startswith("search ")):
        return True
    if term_l and first_l in {
        f"search {term_l}",
        f"search: {term_l}",
        f'search "{term_l}"',
        f"search “{term_l}”",
        f"search '{term_l}'",
    }:
        return True
    if len(lines) > 1:
        rest_l = "\n".join(lines[1:]).lower()
        if any(h in rest_l for h in _NON_CONTACT_SEARCH_SUBTITLE_HINTS):
            return True
    return False


_ENGLISH_UI_CONTROL_LABELS: frozenset[str] = frozenset(
    {
        "minimize",
        "maximize",
        "unmaximize",
        "restore",
        "close",
        "pin",
        "unpin",
        "chats",
        "contacts",
        "favorites",
        "moments",
        "channels",
        "mini programs",
        "settings",
        "send(s)",
        "send (s)",
        "send",
        "emoji",
        "stickers",
        "send file",
        "screenshot",
        "chat history",
        "voice call",
        "video call",
        "audio call",
        "hold to talk",
    }
)
_CHINESE_UI_CONTROL_LABELS: frozenset[str] = frozenset(
    {
        "最小化",
        "最大化",
        "还原",
        "关闭",
        "置顶",
        "取消置顶",
        "通讯录",
        "收藏",
        "朋友圈",
        "视频号",
        "小程序",
        "设置",
        "发送(s)",
        "发送（s）",
        "发送",
        "表情",
        "发送文件",
        "截图",
        "聊天记录",
        "语音聊天",
        "视频聊天",
        "语音通话",
        "视频通话",
        "按住说话",
    }
)
_ENGLISH_SESSION_TITLES: frozenset[str] = frozenset(
    {
        "official accounts",
        "weixin team",
        "wechat team",
        "file transfer",
        "service notifications",
        "service accounts",
        "subscription accounts",
        "minimized",
        "minimized chats",
    }
)
_CHINESE_SESSION_TITLES: frozenset[str] = frozenset(
    {
        "公众号",
        "微信团队",
        "文件传输助手",
        "服务通知",
        "服务号",
        "订阅号",
    }
)
_ENGLISH_SESSION_SNIPPETS: tuple[str, ...] = (
    "[sticker]",
    "[image]",
    "[photo]",
    "[voice]",
    "[video]",
    "[file]",
    "[link]",
    "voice call",
    "video call",
)
_CHINESE_SESSION_SNIPPETS: tuple[str, ...] = (
    "[动画表情]",
    "[图片]",
    "[语音]",
    "[视频]",
    "[文件]",
    "[链接]",
    "语音通话",
    "视频通话",
)


def detect_wechat_ui_english(root: AtspiNode | None) -> bool:
    """Return True when live WeChat workspace controls expose predominantly English UI labels."""
    if root is None:
        return False
    main_win = _resolve_main_workspace_frame(root)
    en_hits = 0
    zh_hits = 0
    win_name_l = main_win.name.strip().lower()
    if win_name_l in {"weixin", "wechat"}:
        en_hits += 1

    for node in main_win.iter_descendants():
        if not node.is_visible:
            continue
        name_l = node.name.strip().lower()
        text_l = node.text.strip().lower()
        disp_l = node.display_text.strip().lower()
        if not name_l and not text_l:
            continue
        if node.role in {"list", "table", "scroll pane", "panel"}:
            if name_l in {"chats", "chat list", "messages", "chat messages"}:
                en_hits += 2
            elif name_l in {"会话", "会话列表", "聊天", "消息", "消息列表"}:
                zh_hits += 1
        elif node.role in _INPUT_ROLES or "editable" in node.states:
            if text_l in {"search", "input"}:
                en_hits += 3
            elif name_l in {"search", "input"}:
                en_hits += 2
            if text_l in {"搜索", "输入", "输入消息"}:
                zh_hits += 3
            elif name_l in {"搜索", "输入", "输入消息"}:
                zh_hits += 1
        elif node.role in {
            "push button",
            "button",
            "toggle button",
            "tool button",
            "radio button",
            "page tab",
            "icon",
            "label",
            "static",
        }:
            if disp_l in _ENGLISH_UI_CONTROL_LABELS or name_l in _ENGLISH_UI_CONTROL_LABELS:
                en_hits += 2
            elif disp_l in _CHINESE_UI_CONTROL_LABELS or name_l in _CHINESE_UI_CONTROL_LABELS:
                zh_hits += 2
        elif node.role in {"list item", "table cell", "tree item"}:
            lines = [ln.strip().lower() for ln in disp_l.splitlines() if ln.strip()]
            if not lines:
                continue
            first_l = lines[0]
            if first_l in _ENGLISH_SESSION_TITLES:
                en_hits += 2
            elif first_l in _CHINESE_SESSION_TITLES:
                zh_hits += 2
            if len(lines) > 1:
                rest_l = " ".join(lines[1:])
                if any(tok in rest_l for tok in _ENGLISH_SESSION_SNIPPETS):
                    en_hits += 2
                elif any(tok in rest_l for tok in _CHINESE_SESSION_SNIPPETS):
                    zh_hits += 2

    return en_hits > zh_hits


def _extract_search_item_label(node: AtspiNode) -> str:
    """Return a search dropdown item's direct label or compact Qt6 QML child static/label text."""
    direct = node.display_text
    if direct:
        return direct
    if node.role not in _CLICKABLE_ITEM_ROLES:
        return ""
    if node.has_bounds and (node.width > 480 or node.height > 120):
        return ""
    parts: list[str] = []
    for child in node.iter_descendants(include_self=False):
        if not child.is_visible or child.role not in {"label", "static", "text"}:
            continue
        ct = (child.display_text or child.name).strip()
        if ct and len(ct) <= 80 and ct not in parts:
            parts.append(ct)
            if len(parts) >= 3:
                break
    return "\n".join(parts)


def _is_standalone_search_browser_window(node: AtspiNode) -> bool:
    """Return True if a top-level frame/window is WeChat's standalone WeChatAppEx Search browser."""
    if node.role not in {"frame", "window"}:
        return False
    wname_l = node.name.strip().lower()
    if not wname_l or wname_l in _MAIN_WINDOW_NAMES:
        return False
    return (
        wname_l.endswith("- search")
        or " - search" in wname_l
        or "搜一搜" in wname_l
        or "wechatappex" in wname_l
    )


def _scan_search_dropdown(root: AtspiNode, *, search_term: str = "") -> tuple[list[AtspiNode], bool]:
    """Scan active search dropdown and return `(contact_candidates, saw_non_contact_rows)`."""
    main_win = _resolve_main_workspace_frame(root)
    search_box = find_search_input(main_win)
    root_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    root_y = main_win.y if main_win.has_bounds else (root.y if root.has_bounds else 0)
    root_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    root_bottom = main_win.bottom if main_win.has_bounds else (root.bottom if root.has_bounds else 800)
    max_left_x = max((search_box.right + 160) if (search_box and search_box.has_bounds) else 420, 420)
    min_safe_y = root_y + 36

    excluded_bg_ids: set[int] = set()
    for container in root.iter_descendants():
        if _is_standalone_search_browser_window(container):
            for desc in container.iter_descendants(include_self=True):
                excluded_bg_ids.add(id(desc))
            continue
        if container.role in {"list", "table", "scroll pane", "panel"}:
            if container.name.strip().lower() in _BACKGROUND_MAIN_LIST_NAMES:
                for desc in container.iter_descendants(include_self=True):
                    excluded_bg_ids.add(id(desc))

    candidates: list[AtspiNode] = []
    seen_ids: set[int] = set()
    saw_non_contact = False

    def _add_if_candidate(node: AtspiNode, *, in_search_container: bool) -> None:
        nonlocal saw_non_contact
        if id(node) in seen_ids or not node.is_visible or not node.has_bounds:
            return
        if not in_search_container and id(node) in excluded_bg_ids:
            return
        if in_search_container and id(node) in excluded_bg_ids and _is_standalone_search_browser_window(node):
            return
        cx, cy = node.center
        if cx < root_x or cx > min(root_x + root_w, max_left_x):
            return
        if cy < min_safe_y or cy >= root_bottom:
            return
        label = _extract_search_item_label(node)
        if not label:
            return
        first_hdr = label.splitlines()[0].strip().lower().rstrip(":：").strip()
        if is_non_contact_search_item(label, search_term):
            if first_hdr not in _CONTACT_SEARCH_SECTIONS and first_hdr not in _WINDOW_CONTROL_LABELS:
                saw_non_contact = True
            return
        seen_ids.add(id(node))
        if node.display_text:
            candidates.append(node)
        else:
            candidates.append(
                AtspiNode(
                    role=node.role,
                    name=label,
                    text=label,
                    states=node.states,
                    bounds=node.bounds,
                    actions=list(node.actions),
                    children=node.children,
                    _native=node._native,
                )
            )

    for container in root.iter_descendants():
        if not container.is_visible or id(container) in excluded_bg_ids:
            continue
        cname = container.name.strip().lower()
        if cname in _BACKGROUND_MAIN_LIST_NAMES:
            continue
        if container.role in {"list", "menu", "popup menu", "table", "tree", "panel"} and any(
            k in cname for k in ("search", "搜索", "result", "结果", "candidate", "候选")
        ):
            in_excluded_section = False
            for child in container.iter_descendants(include_self=False):
                if not child.is_visible or id(child) in excluded_bg_ids:
                    continue
                raw_lbl = _extract_search_item_label(child).strip()
                if raw_lbl and "\n" not in raw_lbl:
                    hdr_l = raw_lbl.lower().rstrip(":：").strip()
                    if hdr_l in _NON_CONTACT_SEARCH_SECTIONS:
                        in_excluded_section = True
                        saw_non_contact = True
                        continue
                    if hdr_l in _CONTACT_SEARCH_SECTIONS:
                        in_excluded_section = False
                        continue
                if in_excluded_section:
                    if child.role in _CLICKABLE_ITEM_ROLES and raw_lbl:
                        saw_non_contact = True
                    continue
                if child.role in _CLICKABLE_ITEM_ROLES:
                    _add_if_candidate(child, in_search_container=True)

    if candidates or saw_non_contact:
        return candidates, saw_non_contact

    if search_box is not None and search_box.has_bounds:
        min_y = max(min_safe_y, search_box.bottom - 4)
        in_excluded_section = False
        for node in root.iter_descendants():
            if node is search_box or not node.is_visible or not node.has_bounds:
                continue
            if id(node) in excluded_bg_ids:
                continue
            if node.y >= min_y and node.x <= max_left_x:
                raw_lbl = _extract_search_item_label(node).strip()
                if raw_lbl and "\n" not in raw_lbl:
                    hdr_l = raw_lbl.lower().rstrip(":：").strip()
                    if hdr_l in _NON_CONTACT_SEARCH_SECTIONS:
                        in_excluded_section = True
                        saw_non_contact = True
                        continue
                    if hdr_l in _CONTACT_SEARCH_SECTIONS:
                        in_excluded_section = False
                        continue
                if in_excluded_section:
                    if node.role in {"list item", "menu item", "table cell", "tree item"} and raw_lbl:
                        saw_non_contact = True
                    continue
                if node.role in {"list item", "menu item", "table cell", "tree item"}:
                    _add_if_candidate(node, in_search_container=False)

    return candidates, saw_non_contact


def find_search_candidates(root: AtspiNode, *, search_term: str = "") -> list[AtspiNode]:
    """Return selectable contact/group candidate rows from the active search dropdown.

    Strictly excludes the occluded background `'会话'` / `'Chats'` and `'消息'` / `'Messages'` lists,
    excludes `'聊天记录'` (`Chat History`) and `'搜一搜'` (`Web Search` / `Search`) sections/rows, and restricts
    candidate coordinates to the left search pane below the window control strip.
    """
    candidates, _ = _scan_search_dropdown(root, search_term=search_term)
    return candidates


def has_non_contact_search_only(root: AtspiNode, *, search_term: str = "") -> bool:
    """Return True iff the active search dropdown shows only non-contact rows (e.g. Search/Web Search/Chat History)."""
    candidates, saw_non_contact = _scan_search_dropdown(root, search_term=search_term)
    return not candidates and saw_non_contact


def find_visible_session_item(
    root: AtspiNode,
    unique_title: str,
    *,
    allow_normalized: bool = True,
) -> AtspiNode | None:
    """Locate a uniquely-named contact/group row directly visible in the left `'会话'` / `'Chats'` list."""
    clean = (unique_title or "").strip()
    if not clean:
        return None
    if is_search_overlay_active(root):
        return None
    norm_target = normalize_chat_title(clean) if allow_normalized else ""
    main_win = _resolve_main_workspace_frame(root)
    root_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    root_y = main_win.y if main_win.has_bounds else (root.y if root.has_bounds else 0)
    root_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    root_bottom = main_win.bottom if main_win.has_bounds else (root.bottom if root.has_bounds else 800)
    min_right_x = _detect_chat_pane_min_x(main_win, root_x, root_w)
    search_box = find_search_input(main_win)
    min_safe_y = root_y + 40
    if search_box is not None and search_box.has_bounds:
        min_safe_y = max(min_safe_y, search_box.bottom + 2)

    matches: list[AtspiNode] = []
    seen_ids: set[int] = set()
    for container in main_win.iter_descendants():
        if not container.is_visible:
            continue
        if container.role not in {"list", "table", "scroll pane", "panel"}:
            continue
        if container.name.strip().lower() not in _CHATS_SESSION_LIST_NAMES:
            continue
        c_min_x = max(root_x, container.x) if container.has_bounds else root_x
        c_max_x = min(min_right_x, container.right) if container.has_bounds else min_right_x
        c_min_y = max(min_safe_y, container.y) if container.has_bounds else min_safe_y
        c_max_y = min(root_bottom, container.bottom) if container.has_bounds else root_bottom
        for item in container.iter_descendants(include_self=False):
            if id(item) in seen_ids or not item.is_visible or not item.has_bounds:
                continue
            if item.role not in {"list item", "table cell", "tree item"}:
                continue
            cx, cy = item.center
            if cx < c_min_x or cx >= c_max_x:
                continue
            if cy < c_min_y + 4 or cy >= c_max_y - 4:
                continue
            raw = item.display_text
            if not raw:
                continue
            first_line = raw.splitlines()[0].strip()
            if not first_line:
                continue
            if first_line == clean or (
                allow_normalized and norm_target and normalize_chat_title(first_line) == norm_target
            ):
                seen_ids.add(id(item))
                matches.append(item)

    return matches[0] if len(matches) == 1 else None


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


def _detect_messages_top_y(root: AtspiNode, root_x: int, root_y: int) -> int | None:
    """Detect the top Y boundary of the right-hand Messages list so header scan never enters chat bubbles."""
    messages_y: int | None = None
    for node in root.iter_descendants():
        if not node.is_visible or not node.has_bounds:
            continue
        if node.role not in {"list", "panel", "scroll pane", "table"}:
            continue
        if node.name.strip().lower() in {"messages", "消息", "消息列表", "chat messages"}:
            if node.width >= 200 and node.x >= root_x + 200 and node.y > root_y + 36:
                messages_y = node.y if messages_y is None else min(messages_y, node.y)
    return messages_y


def read_active_chat_title(root: AtspiNode) -> str | None:
    """Read the right-hand main chat pane top-bar header title (raw, preserving group count)."""
    main_win = _resolve_main_workspace_frame(root)
    root_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    root_y = main_win.y if main_win.has_bounds else (root.y if root.has_bounds else 0)
    root_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    min_right_x = _detect_chat_pane_min_x(main_win, root_x, root_w)
    messages_y = _detect_messages_top_y(main_win, root_x, root_y)
    max_header_y = (messages_y - 1) if messages_y is not None else (root_y + 80)
    voip_ids = _collect_voip_excluded_ids(root)

    for node in main_win.iter_descendants():
        if not node.is_visible or id(node) in voip_ids:
            continue
        name_l = node.name.lower()
        if any(k in name_l for k in ("chat_title", "chat-title", "chat title", "聊天标题", "会话标题")):
            if node.has_bounds and node.x >= min_right_x and node.y <= max_header_y:
                title = (node.text or node.name).strip()
                if (
                    title
                    and title.lower() not in {"chat_title", "chat-title", "chat title", "聊天标题", "会话标题"}
                    and not _STANDALONE_GROUP_COUNT_RE.match(title)
                ):
                    return title
            for child in node.iter_descendants(include_self=False):
                if not child.is_visible or not child.has_bounds or id(child) in voip_ids:
                    continue
                if child.x < min_right_x or child.y > max_header_y:
                    continue
                ctitle = child.display_text
                if (
                    ctitle
                    and ctitle.lower() not in _HEADER_IGNORE_LABELS
                    and not _STANDALONE_GROUP_COUNT_RE.match(ctitle)
                ):
                    return ctitle
        if node.role in {"heading", "title bar"} and node.display_text:
            if node.has_bounds and node.x >= min_right_x and node.y <= max_header_y:
                if (
                    node.display_text.lower() not in _HEADER_IGNORE_LABELS
                    and not _STANDALONE_GROUP_COUNT_RE.match(node.display_text)
                ):
                    return node.display_text

    min_button_y = root_y + 36

    scored: list[tuple[int, int, str]] = []
    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        if node.role not in {"label", "heading", "static", "text", "push button"}:
            continue
        if "editable" in node.states:
            continue
        if node.role == "push button" and node.y < min_button_y:
            continue
        txt = node.display_text
        if not txt or txt.lower() in _HEADER_IGNORE_LABELS or _STANDALONE_GROUP_COUNT_RE.match(txt):
            continue
        if node.x >= min_right_x and node.y <= max_header_y:
            role_rank = 0 if node.role in {"heading", "label", "static"} else 1
            scored.append((role_rank, node.x, txt))

    if scored:
        scored.sort(key=lambda item: (item[0], item[1]))
        return scored[0][2]

    return None


def read_sibling_header_member_count(root: AtspiNode) -> int | None:
    """Read a standalone `(N)` / `（N）` member count badge in the right-hand chat header bar, if separate."""
    main_win = _resolve_main_workspace_frame(root)
    root_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    root_y = main_win.y if main_win.has_bounds else (root.y if root.has_bounds else 0)
    root_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    min_right_x = _detect_chat_pane_min_x(main_win, root_x, root_w)
    messages_y = _detect_messages_top_y(main_win, root_x, root_y)
    max_header_y = (messages_y - 1) if messages_y is not None else (root_y + 80)
    voip_ids = _collect_voip_excluded_ids(root)

    min_button_y = root_y + 36
    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        if node.role not in {"label", "heading", "static", "text", "push button"} or "editable" in node.states:
            continue
        if node.role == "push button" and node.y < min_button_y:
            continue
        if node.x < min_right_x or node.y > max_header_y:
            continue
        m = _STANDALONE_GROUP_COUNT_RE.match(node.display_text)
        if m is not None:
            return int(m.group(1))
    return None


def read_active_chat_member_count(root: AtspiNode, active_title: str | None = None) -> int | None:
    """Read the active group's member count from either a standalone header `(N)` node or inline title suffix."""
    sibling = read_sibling_header_member_count(root)
    if sibling is not None:
        return sibling
    resolved_title = active_title if active_title is not None else read_active_chat_title(root)
    return extract_group_title_count(resolved_title)


def read_selected_session_title(root: AtspiNode) -> str | None:
    """Read the first-line title of the currently selected row in the left `'会话'` / `'Chats'` list, if exposed."""
    main_win = _resolve_main_workspace_frame(root)
    root_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    root_y = main_win.y if main_win.has_bounds else (root.y if root.has_bounds else 0)
    root_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    root_bottom = main_win.bottom if main_win.has_bounds else (root.bottom if root.has_bounds else 800)
    min_right_x = _detect_chat_pane_min_x(main_win, root_x, root_w)

    selected_titles: list[str] = []
    seen_ids: set[int] = set()
    for container in main_win.iter_descendants():
        if not container.is_visible:
            continue
        if container.role not in {"list", "table", "scroll pane", "panel"}:
            continue
        if container.name.strip().lower() not in _CHATS_SESSION_LIST_NAMES:
            continue
        for item in container.iter_descendants(include_self=False):
            if id(item) in seen_ids or not item.is_visible or not item.has_bounds:
                continue
            if item.role not in {"list item", "table cell", "tree item"}:
                continue
            if "selected" not in item.states:
                continue
            cx, cy = item.center
            if cx < root_x or cx >= min_right_x:
                continue
            if cy < root_y + 40 or cy >= root_bottom - 4:
                continue
            raw = item.display_text
            if not raw:
                continue
            first_line = raw.splitlines()[0].strip()
            if first_line:
                seen_ids.add(id(item))
                selected_titles.append(first_line)

    return selected_titles[0] if len(selected_titles) == 1 else None


_NON_MENTION_MENU_ITEMS: frozenset[str] = frozenset(
    {
        "引用",
        "复制",
        "撤回",
        "删除",
        "转发",
        "收藏",
        "多选",
        "打开",
        "另存为",
        "quote",
        "copy",
        "recall",
        "delete",
        "forward",
        "favorite",
        "favorites",
        "select",
        "file",
        "edit",
        "view",
        "help",
        "文件",
        "编辑",
        "视图",
        "帮助",
    }
)


def _is_mention_popup_container(node: AtspiNode) -> bool:
    if not node.is_visible:
        return False
    name_l = node.name.lower()
    has_mention_keyword = any(
        k in name_l for k in ("@", "mention", "提醒", "at_popup", "at-popup", "选择提醒")
    )
    if node.role in {"list", "panel", "table"}:
        if not has_mention_keyword:
            return False
        return any(
            child.is_visible and child.role in _CLICKABLE_ITEM_ROLES and child.display_text
            for child in node.iter_descendants(include_self=False)
        )
    if node.role not in {"popup menu", "menu", "window"}:
        return False
    if node.role == "window" and node.bounds is not None:
        _x, _y, bw, bh = node.bounds
        if bw >= 700 and bh >= 500:
            return False
    clickable_labels = [
        child.display_text.strip()
        for child in node.iter_descendants(include_self=False)
        if child.is_visible and child.role in _CLICKABLE_ITEM_ROLES and child.display_text.strip()
    ]
    if not clickable_labels:
        return False
    if has_mention_keyword:
        return True
    if all(lbl.splitlines()[0].strip().lower() in _NON_MENTION_MENU_ITEMS for lbl in clickable_labels):
        return False
    return True


def _has_open_mention_popup(root: AtspiNode | None) -> bool:
    if root is None:
        return False
    return any(_is_mention_popup_container(node) for node in root.iter_descendants())


_MENTION_ALL_POPUP_LABELS: frozenset[str] = frozenset(
    {"所有人", "全体成员", "all", "@所有人", "@all", "所有人 (all)", "all members"}
)


def find_mention_popup_candidates(root: AtspiNode, display_name: str) -> AtspiNode | None:
    """Locate matching member item in the group '@' mention selection popup."""
    target = display_name.strip()
    if not target:
        return None
    target_l = target.lower()
    is_all_target = target in {"所有人", "全体成员"} or target_l == "all"

    popup_items: list[AtspiNode] = []
    fallback_items: list[AtspiNode] = []

    for node in root.iter_descendants():
        if not node.is_visible:
            continue
        if _is_mention_popup_container(node):
            for child in node.iter_descendants(include_self=False):
                if child.is_visible and child.role in _CLICKABLE_ITEM_ROLES and child.display_text:
                    popup_items.append(child)
        elif node.role in {"menu item", "list item", "table cell"} and child_in_chat_pane(node):
            if node.display_text:
                fallback_items.append(node)

    if is_all_target:
        for pool in (popup_items, fallback_items):
            for item in pool:
                dt = item.display_text.strip()
                first_l = dt.splitlines()[0].strip().lower() if dt else ""
                if dt.lower() in _MENTION_ALL_POPUP_LABELS or first_l in _MENTION_ALL_POPUP_LABELS:
                    return item
        return None

    for pool in (popup_items, fallback_items):
        for item in pool:
            if item.display_text.strip() == target:
                return item
        for item in pool:
            first_line = item.display_text.splitlines()[0].strip()
            if first_line == target:
                return item
        for item in pool:
            if item.display_text.strip().lower() == target_l:
                return item
        for item in pool:
            first_line_l = item.display_text.splitlines()[0].strip().lower()
            if first_line_l == target_l:
                return item
        sub_hits = [item for item in pool if target_l in item.display_text.lower()]
        if sub_hits:
            return min(sub_hits, key=lambda n: len(n.display_text.strip()))

    return None


def find_chat_input_box(root: AtspiNode) -> AtspiNode | None:
    """Locate the main chat message composer input box in the right-hand pane."""
    search_box = find_search_input(root)
    candidates: list[tuple[int, AtspiNode]] = []

    for node in root.iter_descendants():
        if node is search_box or not node.is_visible or not node.has_bounds:
            continue
        is_editable = node.role in _INPUT_ROLES or "editable" in node.states
        if not is_editable:
            continue
        label_l = f"{node.name} {node.text}".lower()
        if "搜索" in label_l or "search" in label_l:
            continue
        score = 0
        if any(k in label_l for k in ("输入", "input", "message", "消息", "发送")):
            score += 100
        if node.x >= 300:
            score += 50
        if node.y >= 300:
            score += 50
        candidates.append((score, node))

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def _extract_compact_button_label(node: AtspiNode) -> str:
    """Return a composer button's direct text/name, falling back to compact QML child static/label text."""
    direct = (node.display_text or node.name).strip()
    if direct:
        return direct
    if node.role not in {
        "push button",
        "button",
        "toggle button",
        "tool button",
        "icon",
        "image",
        "graphic",
        "canvas",
        "panel",
        "filler",
        "static",
        "label",
        "text",
    }:
        return ""
    if node.has_bounds and (node.width > 260 or node.height > 80):
        return ""
    parts: list[str] = []
    for child in node.iter_descendants(include_self=False):
        if not child.is_visible or child.role not in {"label", "static", "text"}:
            continue
        ct = (child.display_text or child.name).strip()
        if ct and len(ct) <= 32 and ct not in parts:
            parts.append(ct)
            if len(parts) >= 2:
                break
    return " ".join(parts)


def _collect_messages_container_ids(root: AtspiNode) -> set[int]:
    """Collect Python object IDs of all nodes inside the right-hand `Messages` / `消息` history container."""
    msg_ids: set[int] = set()
    for container in root.iter_descendants():
        if container.role in {"list", "table", "scroll pane", "panel"}:
            if container.name.strip().lower() in {"messages", "消息", "消息列表", "chat messages"}:
                for desc in container.iter_descendants(include_self=True):
                    msg_ids.add(id(desc))
    return msg_ids


def find_send_button(root: AtspiNode) -> AtspiNode | None:
    """Locate the '发送' / 'Send' push button (including Qt6 QML static/panel controls) in the right chat pane."""
    send_labels = {
        "发送",
        "发送(s)",
        "发送（s）",
        "发送 s",
        "send",
        "send(s)",
        "send (s)",
        "send s",
    }
    preferred_roles = {"push button", "button", "tool button", "toggle button"}
    fallback_roles = {"static", "label", "text", "panel", "filler"}
    main_win = _resolve_main_workspace_frame(root)
    win_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    win_y = main_win.y if main_win.has_bounds else (root.y if root.has_bounds else 0)
    win_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    win_h = main_win.height if main_win.has_bounds else (root.height if root.has_bounds else 800)
    min_composer_y = win_y + min(450, int(win_h * 0.50))
    min_fallback_x = win_x + int(win_w * 0.55)

    best: AtspiNode | None = None
    best_score: tuple[int, int, int] = (-1, -1, -1)
    voip_ids = _collect_voip_excluded_ids(root)
    msg_ids = _collect_messages_container_ids(main_win)
    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids or id(node) in msg_ids:
            continue
        if "editable" in node.states:
            continue
        is_pref = node.role in preferred_roles
        if not is_pref:
            if node.role not in fallback_roles:
                continue
            if not (18 <= node.width <= 200 and 14 <= node.height <= 64):
                continue
            if node.x < min_fallback_x or node.y < min_composer_y:
                continue
        lbl = _extract_compact_button_label(node).strip().lower()
        if lbl in send_labels:
            score = (1 if is_pref else 0, node.y, node.x)
            if best is None or score > best_score:
                best = node
                best_score = score
    return best


def find_voice_button(root: AtspiNode) -> AtspiNode | None:
    """Locate WeChat 4.1.13+ hold-to-talk / click-to-record voice message button in the composer pane."""
    main_win = _resolve_main_workspace_frame(root)
    win_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    win_y = main_win.y if main_win.has_bounds else (root.y if root.has_bounds else 0)
    win_h = main_win.height if main_win.has_bounds else (root.height if root.has_bounds else 800)
    min_composer_y = win_y + min(450, int(win_h * 0.50))

    voip_ids = _collect_voip_excluded_ids(root)
    msg_ids = _collect_messages_container_ids(main_win)
    input_box = find_chat_input_box(main_win)
    btn_roles = {"push button", "button", "toggle button", "tool button", "icon"}
    qml_box_roles = {"image", "graphic", "canvas", "panel", "filler"}
    text_roles = {"label", "static"}
    all_roles = btn_roles | qml_box_roles | text_roles

    best: AtspiNode | None = None
    best_rank = -1
    for node in main_win.iter_descendants():
        if not node.is_visible or id(node) in voip_ids or id(node) in msg_ids:
            continue
        if "editable" in node.states or node.role not in all_roles:
            continue
        if node.has_bounds and (node.x < win_x + 300 or node.y < min_composer_y):
            continue
        if node.role in qml_box_roles:
            if not node.has_bounds or not (12 <= node.width <= 180 and 12 <= node.height <= 64):
                continue
        if node.role in text_roles and input_box is not None and input_box.has_bounds:
            if node.has_bounds and node.y < input_box.y - 8:
                continue

        eff_lbl = (
            _extract_compact_button_label(node)
            if node.role in (btn_roles | qml_box_roles)
            else node.display_text
        )
        raw_combined = f"{node.name} {node.text} {eff_lbl}".strip().lower()
        if not raw_combined:
            continue
        if any(excl in raw_combined for excl in _VOICE_EXCLUDE_KEYWORDS):
            continue

        rank = -1
        if any(kw in raw_combined for kw in _VOICE_SEND_KEYWORDS):
            rank = 3 if node.role in btn_roles else (2 if node.role in qml_box_roles else 1)
        elif node.role in (btn_roles | qml_box_roles) and eff_lbl.strip().lower() in _VOICE_STANDALONE_BUTTON_LABELS:
            rank = 3 if node.role in btn_roles else 2

        if rank < 0:
            continue
        if best is None or rank > best_rank or (rank == best_rank and node.has_bounds and node.y >= best.y):
            best = node
            best_rank = rank

    if best is not None:
        return best

    # Qt6 QML fallback: unnamed microphone icon button sitting immediately left of Send(S) in the bottom composer bar
    send_btn = find_send_button(main_win)
    if send_btn is not None and send_btn.has_bounds:
        min_action_bar_y = (
            (input_box.y + input_box.height // 2)
            if (input_box is not None and input_box.has_bounds)
            else (win_y + int(win_h * 0.65))
        )
        if send_btn.y >= min_action_bar_y:
            send_tree_ids = {id(d) for d in send_btn.iter_descendants(include_self=True)}
            sibling_roles = btn_roles | qml_box_roles
            unnamed_siblings: list[tuple[int, int, AtspiNode]] = []
            for node in main_win.iter_descendants():
                if (
                    id(node) in send_tree_ids
                    or not node.is_visible
                    or not node.has_bounds
                    or "editable" in node.states
                    or id(node) in voip_ids
                    or id(node) in msg_ids
                ):
                    continue
                if node.role not in sibling_roles:
                    continue
                if _extract_compact_button_label(node):
                    continue
                if not (14 <= node.width <= 120 and 14 <= node.height <= 56):
                    continue
                if abs(node.center[1] - send_btn.center[1]) <= 24 and (send_btn.x - 160) <= node.x < send_btn.x:
                    if node.right <= send_btn.x + 8:
                        role_prio = 0 if node.role in btn_roles else 1
                        unnamed_siblings.append((send_btn.x - node.x, role_prio, node))
            if unnamed_siblings:
                unnamed_siblings.sort(key=lambda item: (item[0], item[1]))
                return unnamed_siblings[0][2]

    return None


def _scan_voice_recording_bar_nodes(
    root: AtspiNode | None,
) -> tuple[AtspiNode | None, AtspiNode | None]:
    """Return `(finish_btn, cancel_btn)` if WeChat 4.1.13+ exposes recording bar controls in AT-SPI2."""
    if root is None:
        return None, None
    main_win = _resolve_main_workspace_frame(root)
    pane_left, _pane_top, _pane_right, pane_bottom = detect_messages_viewport_bounds(main_win)
    voip_ids = _collect_voip_excluded_ids(root)
    msg_ids = _collect_messages_container_ids(main_win)
    btn_roles = {"push button", "button", "toggle button", "tool button", "icon"}
    qml_roles = {"panel", "filler", "static", "label", "image", "graphic", "canvas"}

    cancel_btn: AtspiNode | None = None
    finish_candidates: list[tuple[int, int, AtspiNode]] = []
    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids or id(node) in msg_ids:
            continue
        if "editable" in node.states:
            continue
        is_pref = node.role in btn_roles
        if not is_pref:
            if node.role not in qml_roles or not (14 <= node.width <= 180 and 14 <= node.height <= 60):
                continue
        if node.x < pane_left - 12 or node.y < pane_bottom - 16:
            continue
        lbl = _extract_compact_button_label(node).strip().lower()
        if not lbl:
            continue
        if lbl in _VOICE_RECORDING_CANCEL_LABELS:
            cancel_btn = node
        elif lbl in _VOICE_RECORDING_FINISH_LABELS:
            prio = 2 if lbl in {"完成", "发送语音", "done", "send voice"} else 1
            finish_candidates.append((prio, 1 if is_pref else 0, node))

    if cancel_btn is None:
        return None, None
    if not finish_candidates:
        return None, cancel_btn
    finish_candidates.sort(key=lambda item: (item[0], item[1], item[2].x), reverse=True)
    return finish_candidates[0][2], cancel_btn


def find_voice_recording_finish_button(root: AtspiNode | None) -> AtspiNode | None:
    """Return the composer finish/send button if WeChat 4.1.13 is actively showing a click-to-record bar."""
    finish_btn, _cancel_btn = _scan_voice_recording_bar_nodes(root)
    return finish_btn


def find_voice_recording_cancel_button(root: AtspiNode | None) -> AtspiNode | None:
    """Return the composer cancel (`取消` / `Cancel` / `×`) button if a recording bar is open."""
    _finish_btn, cancel_btn = _scan_voice_recording_bar_nodes(root)
    return cancel_btn


def _resolve_main_workspace_frame(root: AtspiNode) -> AtspiNode:
    """Return the primary main chat window inside `root` when `root` is an `application`, else `root`."""
    if root.role == "application":
        voip_ids = _collect_voip_excluded_ids(root)
        mains = [
            c
            for c in root.children
            if c.is_visible and id(c) not in voip_ids and _is_main_chat_top_window(c)
        ]
        if mains:
            return max(
                mains,
                key=lambda w: (
                    1 if _has_main_workspace_markers(w) else 0,
                    (w.width * w.height) if w.has_bounds else 0,
                ),
            )
    return root


def detect_messages_viewport_bounds(root: AtspiNode) -> tuple[int, int, int, int]:
    """Dynamically determine `(pane_left, pane_top, pane_right, pane_bottom)` of the active message list."""
    main_win = _resolve_main_workspace_frame(root)
    win_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    win_y = main_win.y if main_win.has_bounds else (root.y if root.has_bounds else 0)
    win_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    win_h = main_win.height if main_win.has_bounds else (root.height if root.has_bounds else 800)

    voip_ids = _collect_voip_excluded_ids(root)
    best_msg_box: AtspiNode | None = None
    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        if node.role not in {"list", "panel", "scroll pane", "table"}:
            continue
        if node.name.strip().lower() in {"messages", "消息", "消息列表", "chat messages"}:
            if node.width >= 200 and node.height >= 120 and node.x >= win_x + 180:
                if best_msg_box is None or (node.width * node.height) > (best_msg_box.width * best_msg_box.height):
                    best_msg_box = node

    if best_msg_box is not None:
        return (best_msg_box.x, best_msg_box.y, best_msg_box.right, best_msg_box.bottom)

    pane_left = _detect_chat_pane_min_x(main_win, win_x, win_w)
    pane_top = win_y + 80
    pane_right = win_x + win_w
    min_lower_y = win_y + int(win_h * 0.45)
    limit_ys: list[int] = []

    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        if (
            node.role in {"push button", "button", "toggle button", "icon"}
            and node.x >= pane_left - 8
            and node.y >= min_lower_y
            and node.display_text.strip().lower() in _COMPOSER_TOOLBAR_BUTTON_LABELS
        ):
            limit_ys.append(node.y - 2)

    input_box = find_chat_input_box(main_win)
    if input_box is not None and input_box.has_bounds and input_box.y >= min_lower_y:
        limit_ys.append(input_box.y - 2)

    pane_bottom = min(limit_ys) if limit_ys else (win_y + int(win_h * 0.825))
    pane_bottom = max(pane_top + 120, pane_bottom)
    return (pane_left, pane_top, pane_right, pane_bottom)


_SYSTEM_ROW_TEXT_RE = re.compile(
    r"^(?:\d{1,2}:\d{2}(?:\s*[APap][Mm])?|(?:昨天|yesterday|monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tue|wed|thu|fri|sat|sun|星期.)\s*\d{1,2}:\d{2}(?:\s*[APap][Mm])?)$",
    re.IGNORECASE,
)
_SYSTEM_ROW_KEYWORDS: tuple[str, ...] = (
    "撤回了一条消息",
    "recalled a message",
    "拍了拍",
    "tickled",
    "patted",
    "nudged",
    "以下为新消息",
    "new messages below",
    "以上是打招呼的内容",
    "above are greeting",
    "you have added",
    "you've added",
    "now start chatting",
)


def list_chat_message_rows(root: AtspiNode) -> list[AtspiNode]:
    """Return top-to-bottom full-width `list item` message rows inside WeChat's `消息` (`Messages`) list."""
    main_win = _resolve_main_workspace_frame(root)
    pane_left, pane_top, pane_right, pane_bottom = detect_messages_viewport_bounds(main_win)
    pane_w = max(200, pane_right - pane_left)
    voip_ids = _collect_voip_excluded_ids(root)

    msg_containers = [
        n
        for n in main_win.iter_descendants()
        if n.is_visible
        and n.has_bounds
        and id(n) not in voip_ids
        and n.role in {"list", "table", "scroll pane", "panel"}
        and n.name.strip().lower() in {"messages", "消息", "消息列表", "chat messages"}
        and n.width >= 200
    ]
    search_scopes = msg_containers if msg_containers else [main_win]

    raw_rows: list[AtspiNode] = []
    seen_ids: set[int] = set()
    for scope in search_scopes:
        for node in scope.iter_descendants(include_self=False):
            if id(node) in seen_ids or id(node) in voip_ids or not node.is_visible or not node.has_bounds:
                continue
            if node.role not in {"list item", "table cell", "tree item"}:
                continue
            if node.x < pane_left - 6 or node.right > pane_right + 12:
                continue
            vis_top = max(node.y, pane_top)
            vis_bottom = min(node.bottom, pane_bottom)
            if vis_bottom - vis_top < 28:
                continue
            if node.width < int(pane_w * 0.72) or node.height < 36:
                continue
            txt = node.display_text.strip()
            if txt:
                txt_l = txt.lower()
                if _SYSTEM_ROW_TEXT_RE.match(txt) or (
                    node.height <= 44 and any(k in txt_l for k in _SYSTEM_ROW_KEYWORDS)
                ):
                    continue
            seen_ids.add(id(node))
            raw_rows.append(node)

    raw_rows.sort(key=lambda r: (r.y, r.center[1]))
    deduped: list[AtspiNode] = []
    for row in raw_rows:
        if deduped and abs(row.y - deduped[-1].y) < 10 and abs(row.bottom - deduped[-1].bottom) < 10:
            continue
        deduped.append(row)
    return deduped


def find_matching_message_row(
    rows: Sequence[AtspiNode],
    *,
    hint_texts: Sequence[str],
    exclude_hints: Sequence[str] = (),
) -> AtspiNode | None:
    """Match a full-width AT-SPI message row by text hints (preferring earlier/more-specific hints, bottom-most row)."""
    clean_hints = [str(h or "").strip().lower() for h in hint_texts if str(h or "").strip()]
    clean_excludes = [str(e or "").strip().lower() for e in exclude_hints if str(e or "").strip()]
    if not rows or not clean_hints:
        return None

    row_texts: list[tuple[AtspiNode, str]] = []
    for row in rows:
        parts = _collect_visible_texts(row)
        combined = " ".join(parts).strip().lower()
        if not combined:
            continue
        if clean_excludes and any(ex in combined for ex in clean_excludes):
            continue
        row_texts.append((row, combined))

    if not row_texts:
        return None

    for hint in clean_hints:
        matches = [row for row, txt in row_texts if hint in txt]
        if matches:
            return matches[-1]
    return None


def compute_row_bubble_anchor(
    row_bounds: tuple[int, int, int, int],
    *,
    is_outbound: bool,
    is_group: bool = False,
    pane_bounds: tuple[int, int, int, int] | None = None,
) -> tuple[int, int]:
    """Compute a safe click coordinate inside an incoming (left) or outgoing (right) full-width message row."""
    rx, ry, rw, rh = row_bounds
    if pane_bounds is not None:
        p_left, p_top, p_right, p_bottom = pane_bounds
        eff_left = max(rx, p_left)
        eff_right = min(rx + rw, p_right)
        vis_top = max(ry, p_top)
        vis_bot = min(ry + rh, p_bottom)
    else:
        eff_left, eff_right = rx, rx + rw
        vis_top, vis_bot = ry, ry + rh

    if not is_outbound:
        ax = min(eff_right - 24, eff_left + 98)
    else:
        ax = max(eff_left + 24, eff_right - 98)

    top_pad = 24 if (is_group or rh >= 80) else 10
    bot_pad = 10
    ideal_y = ry + top_pad + max(8, (rh - top_pad - bot_pad) // 2)
    ay = max(vis_top + 8, min(vis_bot - 8, ideal_y))
    return (ax, ay)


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

    generic_hints = (
        ("转账", "待你收款", "收款", "transfer", "confirm receipt", "pending receipt")
        if kind == "transfer"
        else ("红包", "微信红包", "恭喜发财", "red packet", "weixin red packet", "wechat red packet", "best wishes")
    )
    scored: list[tuple[int, int, AtspiNode]] = []
    main_win = _resolve_main_workspace_frame(root)
    pane_left, pane_top, _pane_right, pane_bottom = detect_messages_viewport_bounds(main_win)
    voip_ids = _collect_voip_excluded_ids(root)

    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        if "editable" in node.states:
            continue
        if node.x < pane_left - 4 or node.y < pane_top - 4 or node.bottom > pane_bottom + 6:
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


def inspect_payment_modal(root: AtspiNode | None, *, kind: str) -> dict[str, Any]:
    """Inspect an open red-packet or transfer popup dialog in the AT-SPI2 tree."""
    if root is None:
        return {"state": "unknown", "message": "", "button": None}

    voip_ids = _collect_voip_excluded_ids(root)
    dialogs = [
        n
        for n in root.iter_descendants(include_self=False)
        if n.is_visible
        and id(n) not in voip_ids
        and n.role in {"dialog", "alert", "frame", "window"}
        and n is not root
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


def find_outgoing_message_bubble(
    root: AtspiNode,
    *,
    hint_text: str = "",
    outbound_offset: int = 0,
) -> AtspiNode | None:
    """Locate a self-sent (right-aligned) narrow message bubble in the active chat viewport."""
    clean_hint = _norm_ws_lower(hint_text)
    main_win = _resolve_main_workspace_frame(root)
    root_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    root_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    pane_left, pane_top, pane_right, pane_bottom = detect_messages_viewport_bounds(main_win)
    pane_w = max(200, pane_right - pane_left)
    right_threshold_center = root_x + int(root_w * 0.56)
    right_threshold_edge = root_x + int(root_w * 0.66)
    avatar_col_x = pane_right - 75

    text_matches: list[tuple[int, int, AtspiNode]] = []
    right_bubbles: list[AtspiNode] = []
    voip_ids = _collect_voip_excluded_ids(root)

    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        if "editable" in node.states:
            continue
        if node.role in {"popup menu", "menu", "menu item", "dialog", "alert"}:
            continue
        if (
            node.role in {"push button", "button", "toggle button", "icon"}
            and node.display_text.strip().lower() in _COMPOSER_TOOLBAR_BUTTON_LABELS
        ):
            continue
        if node.x < pane_left - 4 or node.y < pane_top - 4 or node.bottom > pane_bottom + 6:
            continue
        if node.width < 20 or node.height < 18:
            continue
        # Exclude full-width QListView `list item` rows & outer message containers from narrow side bubbles
        if node.width >= int(pane_w * 0.75):
            continue
        if node.x >= avatar_col_x and node.width <= 56 and node.height <= 56:
            continue

        cx, _cy = node.center
        is_right = cx >= right_threshold_center or node.right >= right_threshold_edge
        combined = _norm_ws_lower(f"{node.name} {node.text}")

        if clean_hint and combined and clean_hint in combined:
            text_matches.append((1 if is_right else 0, node.y, node))
        if is_right:
            right_bubbles.append(node)

    if text_matches:
        text_matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return text_matches[0][2]

    if not right_bubbles:
        return None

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

    main_win = _resolve_main_workspace_frame(root)
    root_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    root_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    pane_left, pane_top, pane_right, pane_bottom = detect_messages_viewport_bounds(main_win)
    pane_w = max(200, pane_right - pane_left)
    left_avatar_max_x = pane_left + 74
    right_threshold_center = root_x + int(root_w * 0.56)
    right_threshold_edge = root_x + int(root_w * 0.66)

    left_bubbles: list[AtspiNode] = []
    voip_ids = _collect_voip_excluded_ids(root)
    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        if "editable" in node.states:
            continue
        if node.role in {"popup menu", "menu", "menu item", "dialog", "alert"}:
            continue
        if (
            node.role in {"push button", "button", "toggle button", "icon"}
            and node.display_text.strip().lower() in _COMPOSER_TOOLBAR_BUTTON_LABELS
        ):
            continue
        if node.x < pane_left - 4 or node.y < pane_top - 4 or node.bottom > pane_bottom + 6:
            continue
        if node.width < 20 or node.height < 18:
            continue
        if node.width >= int(pane_w * 0.75):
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
                if node.role not in {"menu item", "push button", "button", "label", "static", "text", "list item"}:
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
    """Locate an incoming (left) or outgoing (right) narrow message bubble by text hint or side-relative offset."""
    if is_outbound:
        return find_outgoing_message_bubble(root, hint_text=hint_text, outbound_offset=side_offset)

    clean_hint = _norm_ws_lower(hint_text)
    main_win = _resolve_main_workspace_frame(root)
    root_x = main_win.x if main_win.has_bounds else (root.x if root.has_bounds else 0)
    root_w = main_win.width if main_win.has_bounds else (root.width if root.has_bounds else 1280)
    pane_left, pane_top, pane_right, pane_bottom = detect_messages_viewport_bounds(main_win)
    pane_w = max(200, pane_right - pane_left)
    left_avatar_max_x = pane_left + 74
    right_threshold_center = root_x + int(root_w * 0.56)
    right_threshold_edge = root_x + int(root_w * 0.66)

    text_matches: list[tuple[int, int, AtspiNode]] = []
    left_bubbles: list[AtspiNode] = []
    voip_ids = _collect_voip_excluded_ids(root)

    for node in main_win.iter_descendants():
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        if "editable" in node.states:
            continue
        if node.role in {"popup menu", "menu", "menu item", "dialog", "alert"}:
            continue
        if (
            node.role in {"push button", "button", "toggle button", "icon"}
            and node.display_text.strip().lower() in _COMPOSER_TOOLBAR_BUTTON_LABELS
        ):
            continue
        if node.x < pane_left - 4 or node.y < pane_top - 4 or node.bottom > pane_bottom + 6:
            continue
        if node.width < 20 or node.height < 18:
            continue
        # Exclude full-width QListView `list item` rows & outer message containers from narrow side bubbles
        if node.width >= int(pane_w * 0.75):
            continue
        if node.x < left_avatar_max_x and node.width <= 56 and node.height <= 56:
            continue

        cx, _cy = node.center
        is_left = cx < right_threshold_center and node.right < right_threshold_edge
        combined = _norm_ws_lower(f"{node.name} {node.text}")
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
        voip_ids = _collect_voip_excluded_ids(root)
        for node in root.iter_descendants():
            if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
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

    voip_ids = _collect_voip_excluded_ids(root)
    dialogs = [
        n
        for n in root.iter_descendants(include_self=False)
        if n.is_visible
        and id(n) not in voip_ids
        and n.role in {"dialog", "alert", "frame", "window"}
        and n is not root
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


_MULTISELECT_COMBINE_LABELS: frozenset[str] = frozenset({"combine and forward", "合并转发"})
_MULTISELECT_ONE_BY_ONE_LABELS: frozenset[str] = frozenset({"one-by-one", "one by one", "逐条转发"})
_MULTISELECT_CANCEL_LABELS: frozenset[str] = frozenset({"cancel", "取消"})
_FORWARD_PICKER_TITLE_HINTS: tuple[str, ...] = ("send to", "发送给", "转发给", "选择聊天")
_FORWARD_PICKER_SEND_LABELS: frozenset[str] = frozenset({"send", "发送", "确定", "ok"})
_FORWARD_PICKER_CANCEL_LABELS: frozenset[str] = frozenset({"cancel", "取消"})
_FORWARD_PICKER_SEARCH_HINTS: tuple[str, ...] = ("search", "搜索")
_FORWARD_PICKER_CLEAR_LABELS: frozenset[str] = frozenset({"clear", "清除", "清空"})
_FORWARD_PICKER_LIST_NAMES: frozenset[str] = frozenset(
    {"select contacts to add", "选择要添加的联系人", "选择联系人", "最近聊天", "recent chats"}
)
_MSG_CHECKBOX_MEDIA_TOKENS: dict[str, tuple[str, ...]] = {
    "image": ("image", "图片", "[图片]", "photo", "[photo]"),
    "sticker": ("animated stickers", "animated sticker", "sticker", "动画表情", "[动画表情]"),
    "video": ("video", "视频", "[视频]"),
    "voice": ("voice", "语音", "[语音]", "[voice]", "语音消息"),
    "file": ("file", "文件", "[文件]"),
    "link": ("link", "链接", "[链接]", "mini program", "小程序"),
    "chat_history": ("chat history", "聊天记录", "[聊天记录]"),
    "location": ("location", "位置", "[位置]"),
    "card": ("contact card", "名片", "[名片]"),
    "channels": ("channels", "视频号"),
    "channels_live": ("channels", "视频号", "直播", "live"),
    "note": ("note", "笔记", "[笔记]"),
}
_SYNTHETIC_FILENAME_MEDIA_TYPES: frozenset[str] = frozenset({"image", "video", "sticker", "voice"})


def is_node_checked(node: AtspiNode | None) -> bool:
    """Return True if an AT-SPI check box / toggle node currently exposes the `checked` state."""
    return node is not None and "checked" in node.states


def list_multiselect_message_checkboxes(root: AtspiNode) -> list[AtspiNode]:
    """Return top-to-bottom visible `[check box]` message rows inside WeChat's `Messages`/`消息` list."""
    main_win = _resolve_main_workspace_frame(root)
    pane_left, pane_top, pane_right, pane_bottom = detect_messages_viewport_bounds(main_win)
    pane_w = max(200, pane_right - pane_left)
    voip_ids = _collect_voip_excluded_ids(root)

    msg_containers = [
        n
        for n in main_win.iter_descendants()
        if n.is_visible
        and n.has_bounds
        and id(n) not in voip_ids
        and n.role in {"list", "table", "scroll pane", "panel"}
        and n.name.strip().lower() in {"messages", "消息", "消息列表", "chat messages"}
        and n.width >= 200
    ]
    search_scopes = msg_containers if msg_containers else [main_win]

    rows: list[AtspiNode] = []
    seen_ids: set[int] = set()
    for scope in search_scopes:
        for node in scope.iter_descendants(include_self=False):
            if id(node) in seen_ids or id(node) in voip_ids or not node.is_visible or not node.has_bounds:
                continue
            if node.role != "check box":
                continue
            if node.x < pane_left - 6 or node.right > pane_right + 12:
                continue
            vis_top = max(node.y, pane_top)
            vis_bottom = min(node.bottom, pane_bottom)
            if vis_bottom - vis_top < 24:
                continue
            if node.width < int(pane_w * 0.72) or node.height < 30:
                continue
            seen_ids.add(id(node))
            rows.append(node)

    rows.sort(key=lambda r: (r.y, r.center[1]))
    deduped: list[AtspiNode] = []
    for row in rows:
        if deduped and abs(row.y - deduped[-1].y) < 10 and abs(row.bottom - deduped[-1].bottom) < 10:
            continue
        deduped.append(row)
    return deduped


def inspect_multiselect_toolbar(root: AtspiNode | None) -> dict[str, Any]:
    """Inspect WeChat's visible bottom multi-select action toolbar (`Combine and Forward` / `合并转发`)."""
    empty: dict[str, Any] = {"active": False, "one_by_one": None, "combine": None, "cancel": None}
    if root is None:
        return empty

    main_win = _resolve_main_workspace_frame(root)
    voip_ids = _collect_voip_excluded_ids(root)
    win_h = main_win.height if main_win.has_bounds else 800
    win_y = main_win.y if main_win.has_bounds else 0
    bottom_min_y = win_y + int(win_h * 0.55)

    toolbars = [
        n
        for n in main_win.iter_descendants()
        if n.is_visible
        and n.has_bounds
        and id(n) not in voip_ids
        and n.role in {"tool bar", "panel", "filler"}
        and n.y >= bottom_min_y
        and n.width >= 300
    ]

    best: dict[str, Any] | None = None
    for tb in toolbars:
        one_by_one: AtspiNode | None = None
        combine: AtspiNode | None = None
        cancel: AtspiNode | None = None
        for node in tb.iter_descendants(include_self=False):
            if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
                continue
            if node.role not in {"push button", "button", "toggle button"}:
                continue
            lbl = node.display_text.strip().lower()
            if not lbl:
                continue
            if combine is None and lbl in _MULTISELECT_COMBINE_LABELS:
                combine = node
            elif one_by_one is None and lbl in _MULTISELECT_ONE_BY_ONE_LABELS:
                one_by_one = node
            elif cancel is None and lbl in _MULTISELECT_CANCEL_LABELS:
                cancel = node
        if combine is not None or one_by_one is not None:
            best = {
                "active": True,
                "one_by_one": one_by_one,
                "combine": combine,
                "cancel": cancel,
            }
            if combine is not None and cancel is not None:
                return best
    return best if best is not None else empty


def _norm_ws_lower(s: str) -> str:
    return " ".join((s or "").split()).strip().lower()


def _score_multiselect_row(
    row_text_l: str,
    target: dict[str, Any],
    *,
    self_nickname_l: str = "",
) -> int:
    """Score how well a visible `[check box]` row label matches a WCDB message target (`0` = no match)."""
    if not row_text_l:
        return 0

    mtype = str(target.get("msg_type") or "text").strip().lower()
    is_out = bool(target.get("is_outbound"))
    raw_sender = str(target.get("sender_name") or "").strip()
    sender_candidates: list[str] = []
    if is_out and self_nickname_l:
        sender_candidates.append(self_nickname_l)
    elif raw_sender:
        ns = self_nickname_l if raw_sender in ("我", "me") else _norm_ws_lower(raw_sender)
        if ns:
            sender_candidates.append(ns)
    raw_aliases = target.get("sender_aliases")
    if isinstance(raw_aliases, (list, tuple, set)):
        for a in raw_aliases:
            na = _norm_ws_lower(str(a or ""))
            if na and na not in sender_candidates:
                sender_candidates.append(na)

    matched_sender_prefix = ""
    for es in sender_candidates:
        if row_text_l.startswith(es + " "):
            if len(es) > len(matched_sender_prefix):
                matched_sender_prefix = es
    sender_hit = bool(matched_sender_prefix) or any(
        row_text_l == es or (len(es) >= 2 and es in row_text_l)
        for es in sender_candidates
    )
    row_body = row_text_l[len(matched_sender_prefix) + 1 :].strip() if matched_sender_prefix else row_text_l

    hint_keys = ("text", "channels_title") if mtype in _SYNTHETIC_FILENAME_MEDIA_TYPES else ("text", "channels_title", "filename")
    text_hints: list[str] = []
    for key in hint_keys:
        val = _norm_ws_lower(str(target.get(key) or ""))
        if val and val not in {"[图片]", "[动画表情]", "[视频]", "[文件]", "[语音]", "[链接]", "[聊天记录]"}:
            text_hints.append(val)

    best_score = 0
    is_plain_text = mtype in {"", "text", "unknown"}
    for hint in text_hints:
        if not hint:
            continue
        if row_body == hint or row_text_l == hint:
            score = 60 if sender_hit else 45
            best_score = max(best_score, score)
            continue
        # Allow truncation/prefix matching for long messages (or explicitly ellipsized rows)
        row_stripped = row_body.rstrip(".…").strip()
        if (len(hint) > 30 or row_body.endswith(("...", "…"))) and len(row_stripped) >= 12:
            if row_body.startswith(hint[:24].strip()) or hint.startswith(row_stripped):
                score = 45 if sender_hit else 30
                best_score = max(best_score, score)
                continue
        # For rich cards (`link`, `channels`, `file`, `chat_history`, `location`, `note`), Qt often prepends
        # a type prefix such as `[Link] ` or `[Channel] ` before the title/filename.
        if not is_plain_text:
            snippet = hint[:28].strip()
            if len(snippet) >= 4 and snippet in row_body:
                score = 35 if sender_hit else 20
                best_score = max(best_score, score)

    if best_score == 0:
        tokens = _MSG_CHECKBOX_MEDIA_TOKENS.get(mtype, ())
        for tok in tokens:
            if tok in row_text_l:
                if sender_candidates and not sender_hit:
                    # Reject another participant's sticker/image row when sender is known
                    return 0
                best_score = 25 if sender_hit else 12
                break

    return best_score


def _target_has_distinctive_text(target: dict[str, Any]) -> bool:
    mtype = str(target.get("msg_type") or "text").strip().lower()
    hint_keys = ("text", "channels_title") if mtype in _SYNTHETIC_FILENAME_MEDIA_TYPES else ("text", "channels_title", "filename")
    for key in hint_keys:
        val = _norm_ws_lower(str(target.get(key) or ""))
        if val and val not in {"[图片]", "[动画表情]", "[视频]", "[文件]", "[语音]", "[链接]", "[聊天记录]"}:
            return True
    return False


def find_visible_chat_row_for_targets(
    rows: Sequence[AtspiNode],
    targets: Sequence[dict[str, Any]],
    *,
    self_nickname: str = "",
    at_bottom: bool = True,
    window_messages: Sequence[dict[str, Any]] | None = None,
    require_unambiguous: bool = False,
) -> tuple[AtspiNode, dict[str, Any]] | None:
    """Find the best visible `list item` message row matching any target (preferring text matches & newest rows).

    When `window_messages` is supplied, uses full-window contiguous alignment so newer non-target
    rows (such as newer `Animated Stickers`) are never mistaken for older scrolled-out targets.
    """
    if not rows or not targets:
        return None
    eff_targets = [
        t
        for t in targets
        if not (
            at_bottom
            and not _target_has_distinctive_text(t)
            and int(t.get("total_offset") or 0) > len(rows) + 2
        )
    ]
    if not eff_targets:
        return None
    if window_messages:
        aligned = match_multiselect_checkboxes(
            rows,
            eff_targets,
            self_nickname=self_nickname,
            window_messages=window_messages,
            require_unambiguous=require_unambiguous,
        )
        if not aligned:
            return None
        tgt_by_lid = {int(t["local_id"]): t for t in eff_targets}
        best_win: tuple[int, int, AtspiNode, dict[str, Any]] | None = None
        for lid, rnode in aligned.items():
            tgt = tgt_by_lid.get(lid)
            if tgt is None:
                continue
            rank = (1 if _target_has_distinctive_text(tgt) else 0, lid)
            if best_win is None or rank > (best_win[0], best_win[1]):
                best_win = (rank[0], rank[1], rnode, tgt)
        return (best_win[2], best_win[3]) if best_win is not None else None

    self_l = _norm_ws_lower(self_nickname)
    row_texts = [_norm_ws_lower(" ".join(_collect_visible_texts(r)) or r.display_text or r.name) for r in rows]
    num_rows = len(rows)
    best: tuple[int, int, int, int, AtspiNode, dict[str, Any]] | None = None
    for ti, tgt in enumerate(eff_targets):
        has_text = _target_has_distinctive_text(tgt)
        if not has_text:
            if not at_bottom:
                continue
            if int(tgt.get("total_offset") or 0) >= num_rows:
                continue
            if require_unambiguous and (
                int(tgt.get("total_offset") or 0) > 0 or int(tgt.get("side_offset") or 0) > 0
            ):
                continue
        matching_rows: list[tuple[int, int]] = []
        for ri in range(num_rows):
            sc = _score_multiselect_row(row_texts[ri], tgt, self_nickname_l=self_l)
            if sc <= 0:
                continue
            matching_rows.append((sc, ri))
        if not matching_rows:
            continue
        if require_unambiguous and len(matching_rows) > 1:
            max_sc = max(sc for sc, _ in matching_rows)
            if sum(1 for sc, _ in matching_rows if sc == max_sc) > 1:
                continue
        for sc, ri in matching_rows:
            rank = (1 if has_text else 0, sc, ri, ti)
            if best is None or rank > (best[0], best[1], best[2], best[3]):
                best = (rank[0], rank[1], rank[2], rank[3], rows[ri], tgt)
    return (best[4], best[5]) if best is not None else None


def match_multiselect_checkboxes(
    rows: Sequence[AtspiNode],
    targets: Sequence[dict[str, Any]],
    *,
    self_nickname: str = "",
    checked_lids: set[int] | frozenset[int] | None = None,
    window_messages: Sequence[dict[str, Any]] | None = None,
    require_unambiguous: bool = False,
) -> dict[int, AtspiNode]:
    """Monotonically match chronological WCDB `targets` to top-to-bottom visible `[check box]` rows.

    When `window_messages` (the complete chronological WCDB tail from oldest target to latest message)
    is provided, performs contiguous in-span alignment across ALL messages in the window and then
    filters to `targets`, preventing newer non-target stickers or similar messages from colliding
    with older targets.
    """
    if not rows or not targets:
        return {}

    self_l = _norm_ws_lower(self_nickname)
    row_texts = [_norm_ws_lower(" ".join(_collect_visible_texts(r)) or r.display_text or r.name) for r in rows]
    row_checked = [is_node_checked(r) for r in rows]
    known_checked = checked_lids or frozenset()
    target_lids = {int(t["local_id"]) for t in targets}

    if window_messages:
        # Merge any missing target into the chronological window by `local_id`
        win_by_lid: dict[int, dict[str, Any]] = {int(m["local_id"]): m for m in window_messages}
        for t in targets:
            tlid = int(t["local_id"])
            if tlid not in win_by_lid:
                win_by_lid[tlid] = t
        seq_msgs = [win_by_lid[lid] for lid in sorted(win_by_lid)]
        num_m = len(seq_msgs)
        num_r = len(rows)

        scores_w: list[list[int]] = []
        for mi in range(num_m):
            m_lid = int(seq_msgs[mi]["local_id"])
            m_is_chk = m_lid in known_checked
            row_scores: list[int] = []
            for ri in range(num_r):
                base_sc = _score_multiselect_row(row_texts[ri], seq_msgs[mi], self_nickname_l=self_l)
                if base_sc > 0 and known_checked and m_lid in target_lids:
                    if m_is_chk == row_checked[ri]:
                        base_sc += 40
                row_scores.append(base_sc)
            scores_w.append(row_scores)

        # In-span contiguous DP: state `(mi, ri, started)` -> `(matched_count, net_score)`.
        # Skipping `mi` before the first matched row (`started=0`) is free; once inside the
        # viewport span (`started=1`), skipping an intermediate message or visible row costs `-10`
        # so contiguous viewport slices lock onto their exact chronological position.
        gap_pen = 10
        dp_s0: list[list[tuple[int, int]]] = [[(0, 0)] * (num_r + 1) for _ in range(num_m + 1)]
        dp_s1: list[list[tuple[int, int]]] = [[(0, 0)] * (num_r + 1) for _ in range(num_m + 1)]
        ch_s0: list[list[int]] = [[0] * (num_r + 1) for _ in range(num_m + 1)]
        ch_s1: list[list[int]] = [[0] * (num_r + 1) for _ in range(num_m + 1)]

        for mi in range(num_m - 1, -1, -1):
            for ri in range(num_r - 1, -1, -1):
                sc = scores_w[mi][ri]

                # started == 1 (inside active viewport span)
                best1 = (0, 0)  # choice 3: end span cleanly here (remaining messages are below viewport)
                best1_ch = 3
                skip_m1 = dp_s1[mi + 1][ri]
                if skip_m1[0] > 0:
                    cand_m1 = (skip_m1[0], skip_m1[1] - gap_pen)
                    if cand_m1 > best1:
                        best1 = cand_m1
                        best1_ch = 0
                skip_r1 = dp_s1[mi][ri + 1]
                if skip_r1[0] > 0:
                    cand_r1 = (skip_r1[0], skip_r1[1] - gap_pen)
                    if cand_r1 > best1:
                        best1 = cand_r1
                        best1_ch = 1
                if sc > 0:
                    nxt1 = dp_s1[mi + 1][ri + 1]
                    cand_p1 = (nxt1[0] + 1, nxt1[1] + sc)
                    if cand_p1 > best1:
                        best1 = cand_p1
                        best1_ch = 2
                dp_s1[mi][ri] = best1
                ch_s1[mi][ri] = best1_ch

                # started == 0 (before first matched row)
                best0 = dp_s0[mi + 1][ri]
                best0_ch = 0
                skip_r0 = dp_s0[mi][ri + 1]
                if skip_r0 > best0:
                    best0 = skip_r0
                    best0_ch = 1
                if sc > 0:
                    nxt0 = dp_s1[mi + 1][ri + 1]
                    cand_p0 = (nxt0[0] + 1, nxt0[1] + sc)
                    if cand_p0 > best0:
                        best0 = cand_p0
                        best0_ch = 2
                dp_s0[mi][ri] = best0
                ch_s0[mi][ri] = best0_ch

        result_w: dict[int, AtspiNode] = {}
        matched_pairs: dict[int, tuple[int, int]] = {}
        mi, ri, started = 0, 0, 0
        while mi < num_m and ri < num_r:
            ch = ch_s1[mi][ri] if started else ch_s0[mi][ri]
            if ch == 2:
                lid = int(seq_msgs[mi]["local_id"])
                if lid in target_lids:
                    result_w[lid] = rows[ri]
                    matched_pairs[lid] = (mi, ri)
                mi += 1
                ri += 1
                started = 1
            elif ch == 1:
                ri += 1
            elif ch == 0:
                mi += 1
            else:
                break

        if require_unambiguous and result_w and dp_s0[0][0][0] > 0:
            best_overall = dp_s0[0][0]
            # Suffix count: number of optimal `started=1` continuations from `(mi, ri)` to span end
            ways_s1: list[list[int]] = [[0] * (num_r + 1) for _ in range(num_m + 1)]
            for r_end in range(num_r + 1):
                ways_s1[num_m][r_end] = 1 if dp_s1[num_m][r_end] == (0, 0) else 0
            for m_end in range(num_m + 1):
                ways_s1[m_end][num_r] = 1 if dp_s1[m_end][num_r] == (0, 0) else 0
            for mi_i in range(num_m - 1, -1, -1):
                for ri_i in range(num_r - 1, -1, -1):
                    target_val = dp_s1[mi_i][ri_i]
                    w_cnt = 0
                    if target_val == (0, 0):
                        w_cnt += 1
                    skip_m_val = dp_s1[mi_i + 1][ri_i]
                    if skip_m_val[0] > 0 and (skip_m_val[0], skip_m_val[1] - gap_pen) == target_val:
                        w_cnt += ways_s1[mi_i + 1][ri_i]
                    skip_r_val = dp_s1[mi_i][ri_i + 1]
                    if skip_r_val[0] > 0 and (skip_r_val[0], skip_r_val[1] - gap_pen) == target_val:
                        w_cnt += ways_s1[mi_i][ri_i + 1]
                    sc_i = scores_w[mi_i][ri_i]
                    if sc_i > 0:
                        nxt_val = dp_s1[mi_i + 1][ri_i + 1]
                        if (nxt_val[0] + 1, nxt_val[1] + sc_i) == target_val:
                            w_cnt += ways_s1[mi_i + 1][ri_i + 1]
                    ways_s1[mi_i][ri_i] = w_cnt

            # Prefix count: number of optimal span prefixes reaching `(mi, ri)` in `started=1`
            pref_s1: list[list[int]] = [[0] * (num_r + 1) for _ in range(num_m + 1)]
            total_opt_spans = 0
            edge_opt_spans: dict[tuple[int, int], int] = {}
            for mi_i in range(num_m):
                for ri_i in range(num_r):
                    sc_i = scores_w[mi_i][ri_i]
                    # Span starting right at `(mi_i, ri_i)` (`started: 0 -> 1`)
                    if sc_i > 0:
                        nxt_val = dp_s1[mi_i + 1][ri_i + 1]
                        if (nxt_val[0] + 1, nxt_val[1] + sc_i) == best_overall:
                            start_ways = ways_s1[mi_i + 1][ri_i + 1]
                            total_opt_spans += start_ways
                            pref_s1[mi_i + 1][ri_i + 1] += 1
                            edge_opt_spans[(mi_i, ri_i)] = edge_opt_spans.get((mi_i, ri_i), 0) + start_ways

                    p_here = pref_s1[mi_i][ri_i]
                    if p_here <= 0:
                        continue
                    cur_val = dp_s1[mi_i][ri_i]
                    skip_m_val = dp_s1[mi_i + 1][ri_i]
                    if skip_m_val[0] > 0 and (skip_m_val[0], skip_m_val[1] - gap_pen) == cur_val:
                        pref_s1[mi_i + 1][ri_i] += p_here
                    skip_r_val = dp_s1[mi_i][ri_i + 1]
                    if skip_r_val[0] > 0 and (skip_r_val[0], skip_r_val[1] - gap_pen) == cur_val:
                        pref_s1[mi_i][ri_i + 1] += p_here
                    if sc_i > 0:
                        nxt_val = dp_s1[mi_i + 1][ri_i + 1]
                        if (nxt_val[0] + 1, nxt_val[1] + sc_i) == cur_val:
                            pref_s1[mi_i + 1][ri_i + 1] += p_here
                            edge_opt_spans[(mi_i, ri_i)] = (
                                edge_opt_spans.get((mi_i, ri_i), 0) + p_here * ways_s1[mi_i + 1][ri_i + 1]
                            )

            if total_opt_spans > 0:
                for lid, pair in list(matched_pairs.items()):
                    if edge_opt_spans.get(pair, 0) < total_opt_spans:
                        result_w.pop(lid, None)

        return result_w

    num_t = len(targets)
    num_r = len(rows)

    scores: list[list[int]] = []
    for ti in range(num_t):
        t_lid = int(targets[ti]["local_id"])
        t_is_chk = t_lid in known_checked
        row_scores_t: list[int] = []
        for ri in range(num_r):
            base_sc = _score_multiselect_row(row_texts[ri], targets[ti], self_nickname_l=self_l)
            if base_sc > 0 and known_checked:
                if t_is_chk == row_checked[ri]:
                    base_sc += 40
            row_scores_t.append(base_sc)
        scores.append(row_scores_t)

    # DP over (target_index, row_index) -> (matched_count, total_score)
    # Choice at (ti, ri): skip target ti, skip row ri, or pair (ti, ri) when scores[ti][ri] > 0.
    dp: list[list[tuple[int, int]]] = [[(0, 0)] * (num_r + 1) for _ in range(num_t + 1)]
    choice: list[list[int]] = [[0] * (num_r + 1) for _ in range(num_t + 1)]  # 0=skip_t, 1=skip_r, 2=match

    for ti in range(num_t - 1, -1, -1):
        for ri in range(num_r - 1, -1, -1):
            best_val = dp[ti + 1][ri]
            best_ch = 0
            skip_r_val = dp[ti][ri + 1]
            if skip_r_val > best_val:
                best_val = skip_r_val
                best_ch = 1
            sc = scores[ti][ri]
            if sc > 0:
                nxt_cnt, nxt_sc = dp[ti + 1][ri + 1]
                cand = (nxt_cnt + 1, nxt_sc + sc)
                if cand > best_val:
                    best_val = cand
                    best_ch = 2
            dp[ti][ri] = best_val
            choice[ti][ri] = best_ch

    result: dict[int, AtspiNode] = {}
    matched_t_pairs: dict[int, tuple[int, int]] = {}
    ti, ri = 0, 0
    while ti < num_t and ri < num_r:
        ch = choice[ti][ri]
        if ch == 2:
            lid = int(targets[ti]["local_id"])
            result[lid] = rows[ri]
            matched_t_pairs[lid] = (ti, ri)
            ti += 1
            ri += 1
        elif ch == 1:
            ri += 1
        else:
            ti += 1

    if require_unambiguous and result and dp[0][0][0] > 0:
        ways_dp: list[list[int]] = [[0] * (num_r + 1) for _ in range(num_t + 1)]
        for r_end in range(num_r + 1):
            ways_dp[num_t][r_end] = 1
        for t_end in range(num_t + 1):
            ways_dp[t_end][num_r] = 1
        for ti_i in range(num_t - 1, -1, -1):
            for ri_i in range(num_r - 1, -1, -1):
                cur_best = dp[ti_i][ri_i]
                w_c = 0
                if dp[ti_i + 1][ri_i] == cur_best:
                    w_c += ways_dp[ti_i + 1][ri_i]
                if dp[ti_i][ri_i + 1] == cur_best:
                    w_c += ways_dp[ti_i][ri_i + 1]
                sc_i = scores[ti_i][ri_i]
                if sc_i > 0:
                    nxt_c, nxt_s = dp[ti_i + 1][ri_i + 1]
                    if (nxt_c + 1, nxt_s + sc_i) == cur_best:
                        w_c += ways_dp[ti_i + 1][ri_i + 1]
                ways_dp[ti_i][ri_i] = w_c

        pref_dp: list[list[int]] = [[0] * (num_r + 1) for _ in range(num_t + 1)]
        pref_dp[0][0] = 1
        edge_ways_dp: dict[tuple[int, int], int] = {}
        for ti_i in range(num_t):
            for ri_i in range(num_r):
                p_h = pref_dp[ti_i][ri_i]
                if p_h <= 0:
                    continue
                cur_best = dp[ti_i][ri_i]
                if dp[ti_i + 1][ri_i] == cur_best:
                    pref_dp[ti_i + 1][ri_i] += p_h
                if dp[ti_i][ri_i + 1] == cur_best:
                    pref_dp[ti_i][ri_i + 1] += p_h
                sc_i = scores[ti_i][ri_i]
                if sc_i > 0:
                    nxt_c, nxt_s = dp[ti_i + 1][ri_i + 1]
                    if (nxt_c + 1, nxt_s + sc_i) == cur_best:
                        pref_dp[ti_i + 1][ri_i + 1] += p_h
                        edge_ways_dp[(ti_i, ri_i)] = (
                            edge_ways_dp.get((ti_i, ri_i), 0) + p_h * ways_dp[ti_i + 1][ri_i + 1]
                        )

        total_ways_dp = ways_dp[0][0]
        if total_ways_dp > 0:
            for lid, pair in list(matched_t_pairs.items()):
                if edge_ways_dp.get(pair, 0) < total_ways_dp:
                    result.pop(lid, None)

    return result


def find_forward_picker_dialog(root: AtspiNode | None) -> AtspiNode | None:
    """Locate WeChat 4.x's top-level `WeixinSend To` / `发送给` forward contact picker modal."""
    if root is None:
        return None
    voip_ids = _collect_voip_excluded_ids(root)
    top_nodes = root.children if root.role == "application" else [root]

    for node in top_nodes:
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        name_l = node.name.strip().lower()
        if node.role in {"frame", "window"} and name_l in (_MAIN_WINDOW_NAMES | _MOMENTS_WINDOW_NAMES):
            continue
        if any(h in name_l for h in _FORWARD_PICKER_TITLE_HINTS):
            return node

    for node in top_nodes:
        if not node.is_visible or not node.has_bounds or id(node) in voip_ids:
            continue
        name_l = node.name.strip().lower()
        if node.role in {"frame", "window"} and name_l in (_MAIN_WINDOW_NAMES | _MOMENTS_WINDOW_NAMES):
            continue
        if node.width < 320 or node.height < 260:
            continue
        has_send_to_lbl = False
        has_send_btn = False
        has_cancel_btn = False
        has_search_input = False
        for desc in node.iter_descendants(include_self=False):
            if not desc.is_visible:
                continue
            dl = desc.display_text.strip().lower()
            if desc.role in {"label", "static"} and dl in {"send to", "发送给", "转发给"}:
                has_send_to_lbl = True
            elif desc.role in {"push button", "button"} and dl in _FORWARD_PICKER_SEND_LABELS:
                has_send_btn = True
            elif desc.role in {"push button", "button"} and dl in _FORWARD_PICKER_CANCEL_LABELS:
                has_cancel_btn = True
            elif (desc.role in _INPUT_ROLES or "editable" in desc.states) and any(
                k in dl for k in _FORWARD_PICKER_SEARCH_HINTS
            ):
                has_search_input = True
        if has_send_btn and has_cancel_btn and (has_send_to_lbl or has_search_input):
            return node
    return None


def inspect_forward_picker_dialog(root: AtspiNode | None) -> dict[str, Any]:
    """Inspect controls inside the open `WeixinSend To` / `发送给` forward contact picker modal."""
    dlg = find_forward_picker_dialog(root)
    if dlg is None:
        return {
            "dialog": None,
            "search_input": None,
            "clear_button": None,
            "candidate_list": None,
            "candidates": [],
            "send_button": None,
            "send_enabled": False,
            "cancel_button": None,
        }

    search_input: AtspiNode | None = None
    clear_button: AtspiNode | None = None
    send_button: AtspiNode | None = None
    cancel_button: AtspiNode | None = None
    named_list: AtspiNode | None = None
    fallback_list: AtspiNode | None = None

    for node in dlg.iter_descendants(include_self=False):
        if not node.is_visible or not node.has_bounds:
            continue
        lbl = node.display_text.strip().lower()
        name_l = node.name.strip().lower()
        if search_input is None and (node.role in _INPUT_ROLES or "editable" in node.states):
            if any(h in lbl or h in name_l for h in _FORWARD_PICKER_SEARCH_HINTS):
                search_input = node
        elif clear_button is None and node.role in {"push button", "button"} and lbl in _FORWARD_PICKER_CLEAR_LABELS:
            clear_button = node
        elif send_button is None and node.role in {"push button", "button"} and lbl in _FORWARD_PICKER_SEND_LABELS:
            send_button = node
        elif cancel_button is None and node.role in {"push button", "button"} and lbl in _FORWARD_PICKER_CANCEL_LABELS:
            cancel_button = node
        elif node.role in {"list", "table", "tree"}:
            if name_l in _FORWARD_PICKER_LIST_NAMES:
                named_list = node
            elif fallback_list is None:
                fallback_list = node

    cand_list = named_list or fallback_list
    candidates: list[AtspiNode] = []
    if cand_list is not None:
        for ch in cand_list.iter_descendants(include_self=False):
            if not ch.is_visible or not ch.has_bounds:
                continue
            if ch.role == "check box" and ch.display_text.strip():
                candidates.append(ch)
        if not candidates:
            for ch in cand_list.iter_descendants(include_self=False):
                if not ch.is_visible or not ch.has_bounds:
                    continue
                if ch.role in {"list item", "table cell", "tree item"} and ch.display_text.strip():
                    candidates.append(ch)
        candidates.sort(key=lambda n: (n.y, n.center[1]))

    send_enabled = bool(send_button is not None and "enabled" in send_button.states)
    return {
        "dialog": dlg,
        "search_input": search_input,
        "clear_button": clear_button,
        "candidate_list": cand_list,
        "candidates": candidates,
        "send_button": send_button,
        "send_enabled": send_enabled,
        "cancel_button": cancel_button,
    }


__all__ = [
    "_WINDOW_CONTROL_LABELS",
    "classify_ui_window_context",
    "compute_row_bubble_anchor",
    "detect_exit_confirm_dialog",
    "detect_file_chooser_dialog",
    "detect_login_state",
    "detect_logout_reason",
    "detect_messages_viewport_bounds",
    "detect_wechat_ui_english",
    "find_chat_input_box",
    "find_chat_message_bubble",
    "find_contacts_nav_button",
    "find_context_menu_item",
    "find_context_menu_revoke_item",
    "find_forward_picker_dialog",
    "find_friend_request_accept_button",
    "find_logout_notice_dismiss_button",
    "find_matching_message_row",
    "find_media_preview_original_button",
    "find_media_preview_window",
    "find_mention_popup_candidates",
    "find_message_avatar_coords",
    "find_new_friends_entry",
    "find_outgoing_message_bubble",
    "find_payment_bubble",
    "find_relogin_or_qr_target",
    "find_search_candidates",
    "find_search_input",
    "find_send_button",
    "find_visible_chat_row_for_targets",
    "find_visible_session_item",
    "find_voice_button",
    "find_voice_message_bubble",
    "find_voice_recording_finish_button",
    "has_non_contact_search_only",
    "inspect_forward_picker_dialog",
    "inspect_friend_accept_dialog",
    "inspect_media_preview_controls",
    "inspect_multiselect_toolbar",
    "inspect_payment_modal",
    "is_context_menu_open",
    "is_media_preview_window_open",
    "is_node_checked",
    "is_non_contact_search_item",
    "is_search_overlay_active",
    "list_chat_message_rows",
    "list_multiselect_message_checkboxes",
    "match_multiselect_checkboxes",
    "read_active_chat_member_count",
    "read_active_chat_title",
    "read_selected_session_title",
    "read_sibling_header_member_count",
]
