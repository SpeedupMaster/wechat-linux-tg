"""WeChat 4.x Moments `tid` 64-bit conversions, CDN URL helpers, and `<TimelineObject>` XML parser."""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from wechat_box.sns.isaac64 import _U64_MASK, _clean_meta_attr
from wechat_box.sqlcipher_pool import decompress_wcdb_field

_SNS_ID_SHIFT = 23

_IMG_SIZE_SUFFIX_RE = re.compile(r"/(?:150|200|480)(?=$|\?)")
_ENC_TAG_KEY_RE = re.compile(r"<enc\b[^>]*\bkey=['\"](\d+)['\"]", re.IGNORECASE)
_XML_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_URL_MD5_PARAM_RE = re.compile(r"(?:^|[?&])(?:m|md5)=([0-9a-fA-F]{32})(?:&|$)")
_FINDER_UPGRADE_PLACEHOLDER_HINTS: tuple[str, ...] = (
    "当前微信版本不支持",
    "请升级至最新版本",
    "current wechat version does not support",
    "current weixin version does not support",
)

_ALLOWED_SNS_CDN_SUFFIXES: tuple[str, ...] = (
    ".qpic.cn",
    ".qlogo.cn",
    ".qq.com",
    ".myqcloud.com",
    ".wechat.com",
    ".weixinbridge.com",
)


def tid_to_u64(tid: int | str) -> int:
    """Convert SQLite signed `int64` (often negative) or decimal string into unsigned `uint64`."""
    if isinstance(tid, int):
        return tid & _U64_MASK
    s = str(tid or "").strip()
    if not s:
        return 0
    if s.startswith("-"):
        return int(s, 10) & _U64_MASK
    return int(s, 10) & _U64_MASK


def u64_to_signed64(u: int) -> int:
    """Convert unsigned `uint64` `momentId` into SQLite's two's-complement signed `int64`."""
    val = int(u) & _U64_MASK
    return val - (1 << 64) if val >= (1 << 63) else val


def sns_id_to_seconds(tid: int | str) -> int:
    """Extract Unix timestamp in seconds from WeChat `snsId = (createTime_ms << 23) | rand23`."""
    u = tid_to_u64(tid)
    if u <= 0:
        return 0
    ms = u >> _SNS_ID_SHIFT
    # Sanity range: 2005-01-01 .. 2039-09-07
    if 1_104_537_600_000 <= ms < (1 << 41):
        return int(ms // 1000)
    return 0


def _is_finder_upgrade_placeholder(text: str) -> bool:
    low = (text or "").strip().lower()
    return bool(low) and any(h in low for h in _FINDER_UPGRADE_PLACEHOLDER_HINTS)


def _is_video_cdn_url(url: str) -> bool:
    low = (url or "").lower()
    if any(tok in low for tok in ("vweixinthumb", "/20304/", "/20350/", "picformat=", "wxampicformat=")):
        return False
    return any(
        tok in low for tok in ("snsvideodownload", "/20302/", "finder.video", "wxsnsdy", ".mp4", "video.qq.com")
    )


def is_allowed_sns_cdn_url(url: str, *, allow_test_hosts: bool = False) -> bool:
    s = (url or "").strip()
    if not s:
        return False
    parts = urlsplit(s)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.lower().rstrip(".")
    if allow_test_hosts and host in ("127.0.0.1", "localhost", "testserver"):
        return True
    return any(host == suf.lstrip(".") or host.endswith(suf) for suf in _ALLOWED_SNS_CDN_SUFFIXES)


def build_sns_media_url(
    raw_url: str,
    *,
    token: str = "",
    is_video: bool = False,
    variant: str = "full",
    preserve_http_for_local: bool = True,
) -> str:
    """Normalize a Moments `<media>` URL (`http -> https`, `/150 -> /0`, and `token` query injection)."""
    s = (raw_url or "").strip()
    if not s:
        return ""
    parts = urlsplit(s)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    is_local = host in ("127.0.0.1", "localhost", "testserver")
    scheme = parts.scheme.lower() if (preserve_http_for_local and is_local) else "https"
    path = parts.path
    if not is_video and variant == "full":
        path = _IMG_SIZE_SUFFIX_RE.sub("/0", path)

    clean_tok = _clean_meta_attr(token)
    query = parts.query
    if clean_tok:
        if clean_tok.startswith(("?", "&")) or (
            "=" in clean_tok and ("token=" in clean_tok or "encfilekey=" in clean_tok)
        ):
            frag = clean_tok.lstrip("?&")
            if frag:
                existing_keys = {k for k, _ in parse_qsl(query, keep_blank_values=True)}
                raw_additions: list[str] = []
                for raw_seg in frag.split("&"):
                    if not raw_seg:
                        continue
                    seg_key = raw_seg.split("=", 1)[0]
                    if seg_key and seg_key not in existing_keys:
                        existing_keys.add(seg_key)
                        raw_additions.append(raw_seg)
                if raw_additions:
                    extra_qs = "&".join(raw_additions)
                    query = f"{query}&{extra_qs}" if query else extra_qs
        else:
            existing_keys = {k.lower() for k, _ in parse_qsl(query, keep_blank_values=True)}
            if "token" not in existing_keys:
                tok_pairs = [("token", clean_tok)]
                if "idx" not in existing_keys:
                    tok_pairs.append(("idx", "1"))
                tok_qs = urlencode(tok_pairs)
                if is_video:
                    query = f"{tok_qs}&{query}" if query else tok_qs
                else:
                    query = f"{query}&{tok_qs}" if query else tok_qs

    return urlunsplit((scheme, parts.netloc, path, query, ""))


def normalize_sns_cache_key(url: str, variant: str) -> str:
    """Hashable cache key stripping ephemeral `token` / `idx` query params."""
    parts = urlsplit(url)
    kept = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in ("token", "idx")
    ]
    norm = urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(kept), ""))
    return hashlib.sha256(f"{variant}:{norm}".encode()).hexdigest()[:32]


def _int_val(val: Any, default: int = 0) -> int:
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return default


def _float_val(val: Any, default: float = 0.0) -> float:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return default


def _el_text(parent: ET.Element | None, path: str) -> str:
    if parent is None:
        return ""
    child = parent.find(path)
    if child is not None and child.text:
        return child.text.strip()
    return ""


def _parse_media_node(
    m_el: ET.Element,
    *,
    index: int,
    content_type: int,
    post_enc_key: str,
) -> dict[str, Any] | None:
    mtype = _int_val(_el_text(m_el, "type") or m_el.get("type"))
    url_el = m_el.find("url")
    thumb_el = m_el.find("thumb")

    full_url = (url_el.text or "").strip() if url_el is not None and url_el.text else ""
    thumb_url = (thumb_el.text or "").strip() if thumb_el is not None and thumb_el.text else ""
    if not full_url and not thumb_url:
        return None

    is_video = mtype == 6 or content_type == 15 or _is_video_cdn_url(full_url)

    url_attr_tok = url_el.get("token", "") if url_el is not None else ""
    url_attr_key = url_el.get("key", "") if url_el is not None else ""
    url_attr_enc = url_el.get("enc", "") if url_el is not None else ""

    thumb_attr_tok = thumb_el.get("token", "") if thumb_el is not None else ""
    thumb_attr_key = thumb_el.get("key", "") if thumb_el is not None else ""
    thumb_attr_enc = thumb_el.get("enc", "") if thumb_el is not None else ""

    child_tok = _el_text(m_el, "token")
    child_key = _el_text(m_el, "key") or _el_text(m_el, "enc_key")
    child_enc = _el_text(m_el, "enc")

    full_token = _clean_meta_attr(url_attr_tok, child_tok)
    thumb_token = _clean_meta_attr(thumb_attr_tok, child_tok, url_attr_tok)

    if is_video:
        # Video `url@key` is often placeholder "0"; real key sits on post `<enc key="...">`
        full_key = _clean_meta_attr(post_enc_key, url_attr_key, child_key)
        thumb_key = _clean_meta_attr(thumb_attr_key, child_key, url_attr_key)
    else:
        full_key = _clean_meta_attr(url_attr_key, child_key, post_enc_key)
        thumb_key = _clean_meta_attr(thumb_attr_key, url_attr_key, child_key, post_enc_key)

    full_enc = _clean_meta_attr(url_attr_enc, child_enc) == "1" or bool(full_key)
    thumb_enc = _clean_meta_attr(thumb_attr_enc, url_attr_enc, child_enc) == "1" or bool(thumb_key)

    size_el = m_el.find("size")
    width = _int_val(
        (size_el.get("width") if size_el is not None else None)
        or _el_text(size_el, "width")
        or _el_text(m_el, "width")
    )
    height = _int_val(
        (size_el.get("height") if size_el is not None else None)
        or _el_text(size_el, "height")
        or _el_text(m_el, "height")
    )
    dur = _float_val(_el_text(m_el, "videoDuration") or _el_text(m_el, "duration"))

    item: dict[str, Any] = {
        "index": index,
        "kind": "video" if is_video else "image",
        "full": bool(full_url),
        "_cdn": {
            "full_url": full_url or thumb_url,
            "thumb_url": thumb_url or full_url,
            "full_token": full_token,
            "thumb_token": thumb_token,
            "full_key": full_key,
            "thumb_key": thumb_key,
            "full_enc": full_enc,
            "thumb_enc": thumb_enc,
            "is_video": is_video,
        },
    }
    if width > 0:
        item["width"] = width
    if height > 0:
        item["height"] = height
    if dur > 0:
        item["durationSeconds"] = round(dur, 2) if dur % 1 else int(dur)
    return item


def _parse_share_object(
    tl: ET.Element,
    co: ET.Element | None,
    content_type: int,
    media_items: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """Parse rich share card from `<ContentObject>` and return `(share_dict_or_None, post_kind)`."""
    if co is None:
        post_kind = (
            "video"
            if any(m["kind"] == "video" for m in media_items)
            else ("images" if media_items else "text")
        )
        return None, post_kind

    title = _el_text(co, "title")
    desc = _el_text(co, "description")
    content_url = _el_text(co, "contentUrl")
    src_nick = (
        _el_text(tl, "sourceNickName")
        or _el_text(co, "sourceNickName")
        or _el_text(tl, "appInfo/appName")
    )
    app_id = _el_text(tl, "appInfo/id")

    # 1. WeChat Channels feed (`finderFeed`)
    ff = co.find("finderFeed")
    if ff is not None:
        nick = _el_text(ff, "nickname")
        raw_f_desc = _el_text(ff, "desc")
        if raw_f_desc:
            f_desc = raw_f_desc
        else:
            fb_title = "" if _is_finder_upgrade_placeholder(title) else title
            fb_desc = "" if _is_finder_upgrade_placeholder(desc) else desc
            f_desc = fb_title or fb_desc
        obj_id = _el_text(ff, "objectId")
        obj_nonce_id = _el_text(ff, "objectNonceId")
        feed_type = _int_val(_el_text(ff, "feedType"))
        feed_decode_key = _clean_meta_attr(
            _el_text(ff, "decodeKey"),
            _el_text(ff, "decode_key"),
            _el_text(ff, "videoDecodeKey"),
            _el_text(ff, "encKey"),
        )

        parsed_ff_media: list[dict[str, Any]] = []
        for fm in ff.findall(".//media"):
            m_type_num = _int_val(_el_text(fm, "mediaType"))
            v_u = _el_text(fm, "url") or _el_text(fm, "fullUrl")
            v_tok = _clean_meta_attr(_el_text(fm, "urlToken"), _el_text(fm, "fullUrlToken"))
            c_u = (
                _el_text(fm, "thumbUrl")
                or _el_text(fm, "coverUrl")
                or _el_text(fm, "fullCoverUrl")
                or _el_text(fm, "fullThumbUrl")
            )
            c_tok = _clean_meta_attr(
                _el_text(fm, "thumbUrlToken"),
                _el_text(fm, "coverUrlToken"),
                _el_text(fm, "fullCoverUrlToken"),
                _el_text(fm, "fullThumbUrlToken"),
            )
            m_key = _clean_meta_attr(
                _el_text(fm, "decodeKey"),
                _el_text(fm, "decode_key"),
                _el_text(fm, "videoDecodeKey"),
                _el_text(fm, "encKey"),
                feed_decode_key,
            )
            m_md5 = (_el_text(fm, "md5sum") or _el_text(fm, "md5")).strip().lower()
            if not m_md5 and v_u:
                m_md5_hit = _URL_MD5_PARAM_RE.search(v_u)
                if m_md5_hit:
                    m_md5 = m_md5_hit.group(1).lower()
            m_w = _int_val(_el_text(fm, "width"))
            m_h = _int_val(_el_text(fm, "height"))
            m_dur = _float_val(
                _el_text(fm, "videoPlayLen")
                or _el_text(fm, "videoPlayDuration")
                or _el_text(fm, "videoDuration")
            )
            m_size = _int_val(_el_text(fm, "fileSize") or _el_text(fm, "fullFileSize"))
            is_vid = m_type_num in (4, 9) or (
                m_type_num == 0
                and (feed_type in (4, 9) or m_dur > 0 or _is_video_cdn_url(v_u))
            )
            if v_u or c_u or (is_vid and obj_id):
                parsed_ff_media.append(
                    {
                        "is_video": is_vid,
                        "url": v_u,
                        "url_token": v_tok,
                        "cover_url": c_u,
                        "cover_token": c_tok,
                        "decode_key": m_key,
                        "md5": m_md5,
                        "width": m_w,
                        "height": m_h,
                        "duration": m_dur,
                        "file_size": m_size,
                    }
                )

        vid_entry = next((m for m in parsed_ff_media if m["is_video"]), None)
        primary_cover = (
            (vid_entry["cover_url"] if vid_entry and vid_entry["cover_url"] else "")
            or next((m["cover_url"] for m in parsed_ff_media if m["cover_url"]), "")
        )
        primary_cover_tok = (
            (vid_entry["cover_token"] if vid_entry and vid_entry["cover_url"] else "")
            or next((m["cover_token"] for m in parsed_ff_media if m["cover_url"]), "")
        )

        if vid_entry is not None or (feed_type in (4, 9) and obj_id):
            if not any(m["kind"] == "video" for m in media_items):
                ve = vid_entry or {
                    "url": "",
                    "url_token": "",
                    "cover_url": primary_cover,
                    "cover_token": primary_cover_tok,
                    "decode_key": feed_decode_key,
                    "md5": "",
                    "width": 0,
                    "height": 0,
                    "duration": 0.0,
                    "file_size": 0,
                }
                v_url = str(ve["url"] or "")
                c_url = str(ve["cover_url"] or primary_cover or "")
                c_tok = str(ve["cover_token"] or primary_cover_tok or "")
                v_key = str(ve["decode_key"] or "")
                ch_media: dict[str, Any] = {
                    "index": 0,
                    "kind": "video",
                    "full": True,
                    "_cdn": {
                        "full_url": v_url,
                        "thumb_url": c_url or v_url,
                        "full_token": str(ve["url_token"] or ""),
                        "thumb_token": c_tok if c_url else str(ve["url_token"] or ""),
                        "full_key": v_key,
                        "thumb_key": "",
                        "full_enc": bool(v_key),
                        "thumb_enc": False,
                        "is_video": True,
                        "is_channels": True,
                        "object_id": obj_id,
                        "object_nonce_id": obj_nonce_id,
                        "md5": str(ve["md5"] or ""),
                        "file_size": int(ve["file_size"] or 0),
                        "title": f_desc,
                        "author": nick,
                        "width": int(ve["width"] or 0),
                        "height": int(ve["height"] or 0),
                        "duration_sec": float(ve["duration"] or 0.0),
                    },
                }
                if int(ve["width"] or 0) > 0:
                    ch_media["width"] = int(ve["width"])
                if int(ve["height"] or 0) > 0:
                    ch_media["height"] = int(ve["height"])
                if float(ve["duration"] or 0.0) > 0:
                    dur_v = float(ve["duration"])
                    ch_media["durationSeconds"] = round(dur_v, 2) if dur_v % 1 else int(dur_v)
                media_items.clear()
                media_items.append(ch_media)
        elif not media_items and parsed_ff_media:
            for fm_item in parsed_ff_media:
                img_full = str(fm_item["url"] or fm_item["cover_url"] or "")
                img_thumb = str(fm_item["cover_url"] or fm_item["url"] or "")
                if not img_full and not img_thumb:
                    continue
                img_full_tok = str(fm_item["url_token"] or fm_item["cover_token"] or "")
                img_thumb_tok = str(fm_item["cover_token"] or fm_item["url_token"] or "")
                img_key = str(fm_item["decode_key"] or "")
                img_media: dict[str, Any] = {
                    "index": len(media_items),
                    "kind": "image",
                    "full": bool(img_full),
                    "_cdn": {
                        "full_url": img_full or img_thumb,
                        "thumb_url": img_thumb or img_full,
                        "full_token": img_full_tok,
                        "thumb_token": img_thumb_tok,
                        "full_key": img_key,
                        "thumb_key": "",
                        "full_enc": bool(img_key),
                        "thumb_enc": False,
                        "is_video": False,
                        "is_channels": True,
                        "object_id": obj_id,
                        "object_nonce_id": obj_nonce_id,
                        "md5": str(fm_item["md5"] or ""),
                        "file_size": int(fm_item["file_size"] or 0),
                        "title": f_desc,
                        "author": nick,
                    },
                }
                if int(fm_item["width"] or 0) > 0:
                    img_media["width"] = int(fm_item["width"])
                if int(fm_item["height"] or 0) > 0:
                    img_media["height"] = int(fm_item["height"])
                media_items.append(img_media)

        share_cover = (
            build_sns_media_url(primary_cover, token=primary_cover_tok, is_video=False, variant="full")
            if (primary_cover and primary_cover_tok)
            else primary_cover
        )
        share: dict[str, Any] = {
            "kind": "channels",
            "title": f_desc or (f"{nick}的视频号动态" if nick else "视频号动态"),
            "subtitle": f"@{nick}" if nick and f_desc else "",
            "source": nick or src_nick,
            "coverUrl": share_cover,
            "itemId": obj_id,
        }
        return share, "channels"

    # 2. WeChat Channels Live (`finderLive`)
    fl = co.find("finderLive")
    if fl is not None:
        nick = _el_text(fl, "nickname")
        l_desc = _el_text(fl, "desc") or title or desc
        cover_url = _el_text(fl, "coverUrl") or _el_text(fl, "media/coverUrl")
        live_st_num = _int_val(_el_text(fl, "liveStatus"), default=0)
        live_status = "live" if live_st_num == 1 else ("ended" if live_st_num in (2, 3) else "")
        share = {
            "kind": "channels_live",
            "title": l_desc or (f"{nick}的直播" if nick else "视频号直播"),
            "subtitle": f"@{nick}" if nick and l_desc else "",
            "source": nick or src_nick,
            "coverUrl": cover_url,
            "itemId": _el_text(fl, "finderLiveID") or _el_text(fl, "finderObjectID"),
            "liveStatus": live_status,
        }
        return share, "channels_live"

    # 3. Music / Ting (`musicShareItem` / `tingListenItem` / `content_type == 42`)
    ms = co.find("musicShareItem")
    tl_item = co.find("tingListenItem")
    if ms is not None or tl_item is not None:
        singer = _el_text(ms, "musicSinger") or _el_text(tl_item, "author") or desc
        album = _el_text(ms, "musicAlbumName") or _el_text(tl_item, "albumName")
        cover_url = (
            _el_text(ms, "mvCoverUrl")
            or _el_text(tl_item, "coverUrl")
            or _el_text(co, "songalbumurl")
        )
        audio_url = (
            _el_text(co, "dataUrl")
            or _el_text(ms, "musicDataUrl")
            or _el_text(co, "lowBandUrl")
        )
        kind = "ting_listen" if (tl_item is not None and ms is None) else "music"
        share = {
            "kind": kind,
            "title": title or _el_text(tl_item, "title") or "音乐分享",
            "subtitle": singer,
            "album": album,
            "source": src_nick,
            "url": content_url,
            "audioUrl": audio_url,
            "coverUrl": cover_url,
            "appId": app_id,
        }
        if len(media_items) == 1 and media_items[0]["kind"] == "image":
            media_items[0]["full"] = False
        return share, kind

    # 4. Favorites Note (`noteinfo`)
    ni = co.find("noteinfo")
    if ni is not None:
        texts: list[str] = []
        for item in ni.findall(".//dataitem"):
            if item.get("datatype") == "1":
                t = _el_text(item, "datadesc")
                if t:
                    texts.append(t)
        note_body = " ".join(" ".join(texts).split())
        share = {
            "kind": "note",
            "title": title or (note_body[:80] if note_body else "收藏笔记"),
            "subtitle": desc or (note_body[:140] if title and note_body else ""),
            "source": src_nick or "微信收藏",
            "url": content_url,
        }
        if len(media_items) == 1 and media_items[0]["kind"] == "image":
            media_items[0]["full"] = False
        return share, "note"

    # 5. Mini Program (`weappInfo` / `appbrand`)
    weapp = tl.find("weappInfo") or co.find("weappInfo") or co.find("appbrand")
    if weapp is not None and (_el_text(weapp, "username") or _el_text(weapp, "appUserName")):
        w_name = _el_text(weapp, "appNickName") or src_nick
        share = {
            "kind": "mini_program",
            "title": title or desc or w_name or "小程序",
            "subtitle": desc if title else "",
            "source": w_name,
            "url": content_url,
            "appId": _el_text(weapp, "appId") or app_id,
        }
        if len(media_items) == 1 and media_items[0]["kind"] == "image":
            media_items[0]["full"] = False
        return share, "mini_program"

    # 6. Ignore Sight upgrade dummy placeholder on Type 15 videos
    low_cu = content_url.lower()
    if (
        (title in ("微信小视频", "Weixin Sight") and "upgrade" in low_cu)
        or "common_page__upgrade" in low_cu
        or "sight/upgrade" in low_cu
        or (content_type == 15 and any(m["kind"] == "video" for m in media_items))
    ):
        post_kind = "video" if any(m["kind"] == "video" for m in media_items) else "text"
        return None, post_kind

    # 7. Official Account article (`mmreadershare` or `mp.weixin.qq.com`) & general web links
    mmr = co.find("mmreadershare")
    is_oa = mmr is not None or ("mp.weixin.qq.com" in content_url.lower())
    if is_oa or content_url or (content_type in (3, 5) and (title or desc)):
        kind = "article" if is_oa else "link"
        oa_src = _el_text(mmr, "nickname") or _el_text(tl, "publicUserName") or src_nick
        cover_url = _el_text(mmr, "cover") or ""
        share = {
            "kind": kind,
            "title": title or desc or content_url or ("公众号文章" if is_oa else "分享链接"),
            "subtitle": desc if title else "",
            "source": oa_src,
            "url": content_url,
            "coverUrl": cover_url,
            "appId": app_id,
        }
        if len(media_items) == 1 and media_items[0]["kind"] == "image":
            media_items[0]["full"] = False
        return share, kind

    if any(m["kind"] == "video" for m in media_items):
        return None, "video"
    if media_items:
        return None, "images"
    return None, "text"


def _parse_local_extra_interactions(
    root: ET.Element,
    *,
    contact_resolver: Callable[[str], str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract `(likes, comments)` from `<LocalExtraInfo>` or `<commentList>` inside `SnsDataItem`."""
    likes: list[dict[str, Any]] = []
    comments: list[dict[str, Any]] = []
    seen_likes: set[str] = set()
    seen_comments: set[str] = set()

    def _resolve(uid: str, fb: str = "") -> str:
        if contact_resolver is not None and uid:
            resolved = contact_resolver(uid)
            if resolved and resolved != uid:
                return resolved
        return fb or uid

    extra = root.find(".//LocalExtraInfo")
    if extra is not None:
        like_parent = extra.find("like_user_list")
        if like_parent is not None:
            like_nodes = like_parent.findall("user_comment") or like_parent.findall("item")
            for uc in like_nodes:
                uid = _el_text(uc, "username")
                nick = _el_text(uc, "nickname")
                if uid and uid not in seen_likes:
                    seen_likes.add(uid)
                    likes.append({"user": uid, "name": _resolve(uid, nick)})

        cm_parent = extra.find("comment_user_list")
        if cm_parent is not None:
            cm_nodes = cm_parent.findall("user_comment") or cm_parent.findall("item")
            for pos, uc in enumerate(cm_nodes, start=1):
                uid = _el_text(uc, "username")
                nick = _el_text(uc, "nickname")
                text = _el_text(uc, "content")
                utype = _int_val(_el_text(uc, "type"), default=2)
                has_emoji = uc.find("sns_emoji_data") is not None
                has_img = uc.find("imageinfo") is not None
                if not text and not has_emoji and not has_img and utype == 1:
                    if uid and uid not in seen_likes:
                        seen_likes.add(uid)
                        likes.append({"user": uid, "name": _resolve(uid, nick)})
                    continue
                cid = (
                    _clean_meta_attr(
                        _el_text(uc, "commentId"),
                        _el_text(uc, "commentId2"),
                        _el_text(uc, "comment_id"),
                    )
                    or str(pos)
                )
                dedupe_k = f"{cid}:{uid}:{text}"
                if dedupe_k in seen_comments:
                    continue
                seen_comments.add(dedupe_k)
                rt_user = _clean_meta_attr(
                    _el_text(uc, "replyUsername"),
                    _el_text(uc, "refUsername"),
                    _el_text(uc, "reply_username"),
                )
                rt_id = _clean_meta_attr(
                    _el_text(uc, "replyCommentId"),
                    _el_text(uc, "refCommentId"),
                    _el_text(uc, "reply_comment_id"),
                    _el_text(uc, "ref_comment_id"),
                )
                cm_obj: dict[str, Any] = {
                    "id": cid,
                    "user": uid,
                    "name": _resolve(uid, nick),
                    "text": text,
                    "at": _int_val(_el_text(uc, "createTime") or _el_text(uc, "create_time")),
                    "imageCount": len(uc.findall("imageinfo")),
                    "stickers": [1] * len(uc.findall("sns_emoji_data")),
                }
                if rt_user or rt_id:
                    cm_obj["replyTo"] = {"id": rt_id, "user": rt_user}
                comments.append(cm_obj)

    return likes, comments


def parse_timeline_xml(
    raw_content: str | bytes | None,
    *,
    tid: int | str = 0,
    author: str = "",
    create_time: int = 0,
    self_wxid: str = "",
    contact_resolver: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Parse a `SnsTimeLine.content` XML cell (plain or WCDB Zstd) into a Moments post dict."""
    if raw_content is None:
        return None
    decompressed = decompress_wcdb_field(raw_content)
    if isinstance(decompressed, bytes):
        xml_text = decompressed.decode("utf-8", errors="replace")
    else:
        xml_text = str(decompressed or "")
    xml_text = _XML_ILLEGAL_CHARS_RE.sub("", xml_text).strip()
    if not xml_text:
        return None

    lt_pos = xml_text.find("<")
    if lt_pos > 0:
        xml_text = xml_text[lt_pos:]

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        try:
            root = ET.fromstring(f"<SnsRoot>{xml_text}</SnsRoot>")
        except ET.ParseError:
            return None

    tl = root if root.tag == "TimelineObject" else root.find(".//TimelineObject")
    if tl is None:
        return None

    xml_id = _el_text(tl, "id")
    tid_u64 = tid_to_u64(tid) if tid else tid_to_u64(xml_id or 0)
    if tid_u64 <= 0 and xml_id:
        tid_u64 = tid_to_u64(xml_id)
    pid = str(tid_u64) if tid_u64 > 0 else xml_id

    author_id = (author or _el_text(tl, "username")).strip()
    raw_nick = _el_text(tl, "nickname")
    if contact_resolver is not None and author_id:
        author_name = contact_resolver(author_id) or raw_nick or author_id
    else:
        author_name = raw_nick or author_id

    ts = int(create_time or _int_val(_el_text(tl, "createTime")) or sns_id_to_seconds(tid_u64))
    text = _el_text(tl, "contentDesc")
    co = tl.find("ContentObject")
    content_type = _int_val(_el_text(co, "type") or _el_text(co, "contentStyle"))

    enc_el = tl.find(".//enc")
    post_enc_key = ""
    if enc_el is not None:
        post_enc_key = _clean_meta_attr(enc_el.get("key"), enc_el.text)
    if not post_enc_key:
        m_enc = _ENC_TAG_KEY_RE.search(xml_text)
        if m_enc:
            post_enc_key = _clean_meta_attr(m_enc.group(1))

    media_items: list[dict[str, Any]] = []
    media_descs: list[str] = []
    if co is not None:
        ml = co.find("mediaList")
        if ml is not None:
            for m_el in ml.findall("media"):
                parsed_m = _parse_media_node(
                    m_el,
                    index=len(media_items),
                    content_type=content_type,
                    post_enc_key=post_enc_key,
                )
                if parsed_m is not None:
                    media_items.append(parsed_m)
                mdesc = _el_text(m_el, "description")
                if mdesc:
                    media_descs.append(mdesc)

    if not text and content_type == 54 and media_descs:
        text = media_descs[0]

    share, post_kind = _parse_share_object(tl, co, content_type, media_items)

    loc_out: dict[str, Any] | None = None
    loc_el = tl.find("location")
    if loc_el is not None:
        city = (loc_el.get("city") or _el_text(loc_el, "city")).strip()
        poi_name = (loc_el.get("poiName") or _el_text(loc_el, "poiName")).strip()
        poi_addr = (loc_el.get("poiAddress") or _el_text(loc_el, "poiAddress")).strip()
        if city or poi_name or poi_addr:
            loc_out = {"city": city, "name": poi_name, "address": poi_addr}

    likes, comments = _parse_local_extra_interactions(root, contact_resolver=contact_resolver)
    pinned = _int_val(_el_text(tl, "isTop") or _el_text(root, "LocalExtraInfo/isTop")) > 0
    liked_by_me = bool(self_wxid) and any(lk.get("user") == self_wxid for lk in likes)

    return {
        "id": pid,
        "author": author_id,
        "authorName": author_name,
        "createdAt": ts,
        "text": text,
        "kind": post_kind,
        "media": media_items,
        "share": share,
        "location": loc_out,
        "likes": likes,
        "comments": comments,
        "likedByMe": liked_by_me,
        "pinned": pinned,
        "deleted": False,
    }


def strip_internal_moment_fields(post: dict[str, Any]) -> dict[str, Any]:
    """Return a JSON-serializable copy of `post` without internal `_cdn` keys on `media` items."""
    out = dict(post)
    raw_media = post.get("media")
    if isinstance(raw_media, list):
        clean_media: list[dict[str, Any]] = []
        for item in raw_media:
            if isinstance(item, dict):
                clean_media.append({k: v for k, v in item.items() if not k.startswith("_")})
        out["media"] = clean_media
    return out
