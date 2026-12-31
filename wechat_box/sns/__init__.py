"""WeChat 4.x Moments (`sns/sns.db`) reader, `<TimelineObject>` XML parser, and ISAAC-64 CDN media decryptor."""

from __future__ import annotations

from wechat_box.sns.isaac64 import (
    ISAAC64_GOLDEN,
    ISAAC64_TEST_VECTOR,
    Isaac64,
    SnsError,
    decrypt_sns_media_bytes,
    decrypt_sns_media_file,
    detect_sns_media_mime,
    isaac64_keystream,
    isaac64_self_test,
    parse_isaac64_seed_u64,
    strip_wechat_image_tail,
    verify_isaac64_seed,
    xor_keystream,
)
from wechat_box.sns.manager import (
    _SNS_MEDIA_DISK_CACHE_MAX_BYTES,
    _SNS_MEDIA_DISK_CACHE_MAX_ITEMS,
    _SNS_MEDIA_MAX_BYTES,
    _SNS_UPLOAD_MAX_ITEMS,
    _SNS_UPLOAD_ORPHAN_MAX_AGE_SEC,
    _SNS_UPLOAD_TTL_SEC,
    SnsManager,
)
from wechat_box.sns.xml_parser import (
    build_sns_media_url,
    is_allowed_sns_cdn_url,
    normalize_sns_cache_key,
    parse_timeline_xml,
    sns_id_to_seconds,
    strip_internal_moment_fields,
    tid_to_u64,
    u64_to_signed64,
)

__all__ = [
    "ISAAC64_GOLDEN",
    "ISAAC64_TEST_VECTOR",
    "Isaac64",
    "SnsError",
    "SnsManager",
    "_SNS_MEDIA_DISK_CACHE_MAX_BYTES",
    "_SNS_MEDIA_DISK_CACHE_MAX_ITEMS",
    "_SNS_MEDIA_MAX_BYTES",
    "_SNS_UPLOAD_MAX_ITEMS",
    "_SNS_UPLOAD_ORPHAN_MAX_AGE_SEC",
    "_SNS_UPLOAD_TTL_SEC",
    "build_sns_media_url",
    "decrypt_sns_media_bytes",
    "decrypt_sns_media_file",
    "detect_sns_media_mime",
    "is_allowed_sns_cdn_url",
    "isaac64_keystream",
    "isaac64_self_test",
    "normalize_sns_cache_key",
    "parse_isaac64_seed_u64",
    "parse_timeline_xml",
    "sns_id_to_seconds",
    "strip_internal_moment_fields",
    "strip_wechat_image_tail",
    "tid_to_u64",
    "u64_to_signed64",
    "verify_isaac64_seed",
    "xor_keystream",
]
