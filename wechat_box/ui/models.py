"""Core AT-SPI2 data models, shared constants, and title/text helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from wechat_box.protocols import AtspiBackend

# Trailing group member count suffix: "项目群 (28)", "测试群(12)", "项目群（28）"
_GROUP_COUNT_RE = re.compile(r"\s*[\(（]\s*\d+\s*[\)）]\s*$")
_GROUP_COUNT_CAPTURE_RE = re.compile(r"\s*[\(（]\s*(\d+)\s*[\)）]\s*$")
_STANDALONE_GROUP_COUNT_RE = re.compile(r"^\s*[\(（]\s*(\d+)\s*[\)）]\s*$")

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
        return "showing" in self.states or "visible" in self.states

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


@dataclass
class VoipWindowSnapshot:
    """Structured snapshot of an active or ringing WeChat 4.x VoIP window."""

    state: str = "idle"  # idle | ringing_in | dialing_out | connected
    media: str = "voice"  # voice | video
    is_group_call: bool = False
    peer_name: str = ""
    duration_text: str = ""
    window_bounds: tuple[int, int, int, int] = (0, 0, 1280, 800)
    content_bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    answer_button: AtspiNode | None = None
    reject_button: AtspiNode | None = None
    hangup_button: AtspiNode | None = None
    mute_button: AtspiNode | None = None
    camera_button: AtspiNode | None = None
    switch_voice_button: AtspiNode | None = None


def extract_group_title_count(raw_title: str | None) -> int | None:
    """Extract trailing group member count `(N)` / `（N）` from a chat header title, if present."""
    if not raw_title or not raw_title.strip():
        return None
    m = _GROUP_COUNT_CAPTURE_RE.search(raw_title.strip())
    if m is None:
        return None
    return int(m.group(1))


def normalize_chat_title(raw_title: str) -> str:
    """Strip surrounding whitespace and trailing group member counts like '项目群 (28)'."""
    cleaned = raw_title.strip()
    return _GROUP_COUNT_RE.sub("", cleaned).strip()


def titles_match(
    actual_title: str | None,
    expected_titles: Sequence[str],
    *,
    expected_member_count: int | None = None,
    require_member_count: bool = False,
    actual_member_count: int | None = None,
) -> bool:
    """Compare the active chat top-bar title against expected contact/group titles.

    Supports both exact matches ('测试群 (12)') and normalized matches ('测试群').
    When `expected_member_count` or `require_member_count` is specified (for temporary-title
    unnamed groups), enforces exact un-normalized expected base matching plus member-count checks.
    """
    if not actual_title or not actual_title.strip():
        return False
    actual_clean = actual_title.strip()

    if expected_member_count is not None or require_member_count:
        for exp in expected_titles:
            if not exp or not exp.strip():
                continue
            exp_clean = exp.strip()
            if actual_clean == exp_clean:
                # If `exp_clean` itself ends with `(digits)` (e.g. member nickname `乙(4)`), inline
                # `"甲、乙(4)"` is ambiguous with a 4-member group `"甲、乙"`, so require external count.
                ends_with_num_parens = _GROUP_COUNT_CAPTURE_RE.search(exp_clean) is not None
                if actual_member_count is not None:
                    if expected_member_count is not None and actual_member_count != expected_member_count:
                        continue
                    return True
                if require_member_count or ends_with_num_parens:
                    continue
                return True

            m = _GROUP_COUNT_CAPTURE_RE.search(actual_clean)
            if m is None:
                continue
            inline_count = int(m.group(1))
            stripped_base = actual_clean[: m.start()].strip()
            if stripped_base != exp_clean:
                continue
            if expected_member_count is not None:
                if inline_count != expected_member_count:
                    continue
                if actual_member_count is not None and actual_member_count != expected_member_count:
                    continue
            return True
        return False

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


def child_in_chat_pane(node: AtspiNode) -> bool:
    if not node.has_bounds:
        return True
    return node.x >= 300 and node.y >= 100


__all__ = [
    "AtspiBackend",
    "AtspiNode",
    "VoipWindowSnapshot",
    "_CLICKABLE_ITEM_ROLES",
    "_GROUP_COUNT_CAPTURE_RE",
    "_GROUP_COUNT_RE",
    "_INPUT_ROLES",
    "_STANDALONE_GROUP_COUNT_RE",
    "_collect_visible_texts",
    "_contains_any",
    "child_in_chat_pane",
    "extract_group_title_count",
    "normalize_chat_title",
    "titles_match",
]
