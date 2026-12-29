"""Backward-compatible facade re-exporting UIQueue, UIQueueError, and helpers."""

from __future__ import annotations

from wechat_box.ui.queue import (
    ERROR_STATUS_MAP,
    MAX_BATCH_MEDIA_FILES,
    MAX_FILES_PER_PASTE,
    UIQueue,
    UIQueueError,
    _crop_png_region,
    _is_static_image_to_png,
    is_point_occluded,
    pick_unoccluded_click_point,
    serialized_ui_op,
)

__all__ = [
    "ERROR_STATUS_MAP",
    "MAX_BATCH_MEDIA_FILES",
    "MAX_FILES_PER_PASTE",
    "UIQueue",
    "UIQueueError",
    "_crop_png_region",
    "_is_static_image_to_png",
    "is_point_occluded",
    "pick_unoccluded_click_point",
    "serialized_ui_op",
]
