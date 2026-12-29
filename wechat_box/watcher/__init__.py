"""Modular WCDB watcher package (EventStore, MediaFileLocator, ContactsRepository, MessageInspector, DBWatcher)."""

from __future__ import annotations

from wechat_box.watcher.contacts_repo import ContactsRepository
from wechat_box.watcher.core import _MEDIA_MSG_TYPES, DBWatcher, _LinuxInotifyWatcher
from wechat_box.watcher.event_store import EventStore
from wechat_box.watcher.inspector import MessageInspector
from wechat_box.watcher.media_locator import MediaFileLocator

__all__ = [
    "ContactsRepository",
    "DBWatcher",
    "EventStore",
    "MediaFileLocator",
    "MessageInspector",
    "_LinuxInotifyWatcher",
    "_MEDIA_MSG_TYPES",
]
