"""Shared utility primitives for `tg_bridge` (bounded LRU caches, task supervision, Telegram HTML helpers)."""
from __future__ import annotations

from .cache import BoundedLRUCache
from .tasks import TaskSupervisor
from .tg_helpers import (
    chunk_html_utf16,
    chunk_text_utf16,
    extract_topic_and_reply,
    is_basic_group_peer_error,
    is_safe_public_url,
    is_topic_deleted_error,
    is_transient_error,
    send_html_chunked,
    send_media_with_safe_caption,
    utf16_len,
    utf16_len_of_html,
)

__all__ = [
    "BoundedLRUCache",
    "TaskSupervisor",
    "chunk_html_utf16",
    "chunk_text_utf16",
    "extract_topic_and_reply",
    "is_basic_group_peer_error",
    "is_safe_public_url",
    "is_topic_deleted_error",
    "is_transient_error",
    "send_html_chunked",
    "send_media_with_safe_caption",
    "utf16_len",
    "utf16_len_of_html",
]
