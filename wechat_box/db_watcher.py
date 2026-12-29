"""Backward-compatible facade re-exporting `DBWatcher` and modular `wechat_box.watcher` components."""

from __future__ import annotations

from wechat_box.watcher import (
    _MEDIA_MSG_TYPES,
    ContactsRepository,
    DBWatcher,
    EventStore,
    MediaFileLocator,
    MessageInspector,
    _LinuxInotifyWatcher,
)

__all__ = [
    "ContactsRepository",
    "DBWatcher",
    "EventStore",
    "MediaFileLocator",
    "MessageInspector",
    "_LinuxInotifyWatcher",
    "_MEDIA_MSG_TYPES",
]
