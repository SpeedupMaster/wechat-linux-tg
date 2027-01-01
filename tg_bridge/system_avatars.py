"""Builtin fallback icons for WeChat system sessions without DB avatars.

System sessions like `notifymessage` (Service Notifications / 服务通知) render
client-bundled static icons inside the Linux WeChat binary rather than storing a
remote `big_head_url` in `contact.db` or a cached blob in `head_image.db`.

All helpers here are strictly fallbacks: callers must always prefer real
`contact.db` URLs and `head_image.db` blobs first, invoking
`render_builtin_system_avatar()` only when neither yields an image.
"""

from __future__ import annotations

import functools
import io
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from PIL import ImageDraw

_WHITE = (255, 255, 255)

_COLOR_NOTIFY_ORANGE = (245, 134, 45)
_COLOR_FILEHELPER_GREEN = (1, 194, 96)
_COLOR_WECHAT_GREEN = (7, 193, 96)
_COLOR_WECHAT_BLUE = (39, 130, 215)
_COLOR_SERVICE_BLUE = (20, 133, 238)
_COLOR_FRIENDS_ORANGE = (250, 157, 59)

_ALIASES: dict[str, str] = {
    "notification_messages": "notifymessage",
}


def _pt(s: float, x: float, y: float) -> tuple[float, float]:
    return (s * x, s * y)


def _box(s: float, x0: float, y0: float, x1: float, y1: float) -> tuple[float, float, float, float]:
    return (s * x0, s * y0, s * x1, s * y1)


def _draw_notifymessage(draw: ImageDraw.ImageDraw, s: float, bg: tuple[int, int, int]) -> None:
    """Orange Service Notifications megaphone icon matching Linux WeChat 4.x."""
    # Bottom handle loop (drawn first so the main horn cleanly overlaps its upper join)
    draw.rounded_rectangle(_box(s, 0.355, 0.515, 0.525, 0.685), radius=s * 0.042, fill=_WHITE)
    draw.rounded_rectangle(_box(s, 0.398, 0.558, 0.482, 0.642), radius=s * 0.018, fill=bg)

    # Left mouthpiece cap (separate pill bar on the left side of the megaphone)
    draw.rounded_rectangle(_box(s, 0.225, 0.405, 0.295, 0.565), radius=s * 0.022, fill=_WHITE)

    # Flared trapezoid megaphone body + rounded right rim
    horn_poly = [
        _pt(s, 0.320, 0.405),
        _pt(s, 0.728, 0.285),
        _pt(s, 0.728, 0.685),
        _pt(s, 0.320, 0.565),
    ]
    draw.polygon(horn_poly, fill=_WHITE)
    draw.rounded_rectangle(_box(s, 0.700, 0.285, 0.760, 0.685), radius=s * 0.026, fill=_WHITE)


def _draw_filehelper(draw: ImageDraw.ImageDraw, s: float, bg: tuple[int, int, int]) -> None:
    """Green File Transfer folder icon matching Linux WeChat 4.x."""
    # Back tab + upper folder edge
    draw.rounded_rectangle(_box(s, 0.215, 0.275, 0.465, 0.405), radius=s * 0.040, fill=_WHITE)
    draw.rounded_rectangle(_box(s, 0.215, 0.335, 0.785, 0.725), radius=s * 0.055, fill=_WHITE)
    # Clean horizontal seam separating back tab from front folder pocket
    draw.rectangle(_box(s, 0.215, 0.410, 0.785, 0.440), fill=bg)
    draw.rounded_rectangle(_box(s, 0.215, 0.440, 0.785, 0.725), radius=s * 0.050, fill=_WHITE)


def _draw_weixin(draw: ImageDraw.ImageDraw, s: float, bg: tuple[int, int, int]) -> None:
    """Green Weixin Team overlapping dual chat-bubble emblem."""
    # Larger back bubble (upper-left)
    draw.ellipse(_box(s, 0.165, 0.220, 0.635, 0.605), fill=_WHITE)
    draw.polygon([_pt(s, 0.265, 0.545), _pt(s, 0.225, 0.655), _pt(s, 0.365, 0.585)], fill=_WHITE)
    for cx in (0.325, 0.475):
        draw.ellipse(_box(s, cx - 0.032, 0.345, cx + 0.032, 0.409), fill=bg)

    # Cutout halo separating the front bubble
    draw.ellipse(_box(s, 0.410, 0.410, 0.855, 0.770), fill=bg)

    # Smaller front bubble (lower-right)
    draw.ellipse(_box(s, 0.440, 0.440, 0.825, 0.745), fill=_WHITE)
    draw.polygon([_pt(s, 0.735, 0.695), _pt(s, 0.780, 0.785), _pt(s, 0.650, 0.725)], fill=_WHITE)
    for cx in (0.570, 0.695):
        draw.ellipse(_box(s, cx - 0.026, 0.535, cx + 0.026, 0.587), fill=bg)


def _draw_brandsessionholder(draw: ImageDraw.ImageDraw, s: float, bg: tuple[int, int, int]) -> None:
    """Blue Official / Subscription Accounts list-card icon."""
    # Three crisp horizontal feed rows
    for y0 in (0.275, 0.455, 0.635):
        draw.rounded_rectangle(_box(s, 0.220, y0, 0.320, y0 + 0.095), radius=s * 0.025, fill=_WHITE)
        draw.rounded_rectangle(_box(s, 0.375, y0, 0.780, y0 + 0.095), radius=s * 0.028, fill=_WHITE)


def _draw_brandservicesessionholder(draw: ImageDraw.ImageDraw, s: float, bg: tuple[int, int, int]) -> None:
    """Blue Service Accounts notification bell icon."""
    # Top stem
    draw.ellipse(_box(s, 0.460, 0.200, 0.540, 0.280), fill=_WHITE)
    # Bell dome + body
    draw.ellipse(_box(s, 0.295, 0.255, 0.705, 0.635), fill=_WHITE)
    draw.rectangle(_box(s, 0.295, 0.445, 0.705, 0.610), fill=_WHITE)
    # Flared skirt
    draw.polygon(
        [_pt(s, 0.295, 0.540), _pt(s, 0.705, 0.540), _pt(s, 0.765, 0.665), _pt(s, 0.235, 0.665)],
        fill=_WHITE,
    )
    draw.rounded_rectangle(_box(s, 0.225, 0.625, 0.775, 0.685), radius=s * 0.030, fill=_WHITE)
    # Clapper below skirt
    draw.ellipse(_box(s, 0.435, 0.700, 0.565, 0.800), fill=_WHITE)
    draw.rectangle(_box(s, 0.420, 0.685, 0.580, 0.715), fill=bg)


def _draw_fmessage(draw: ImageDraw.ImageDraw, s: float, _bg: tuple[int, int, int]) -> None:
    """Orange New Friends user-plus silhouette icon."""
    # Head
    draw.ellipse(_box(s, 0.315, 0.245, 0.565, 0.495), fill=_WHITE)
    # Rounded torso / shoulders
    draw.pieslice(_box(s, 0.195, 0.515, 0.685, 0.960), start=180, end=360, fill=_WHITE)
    draw.rounded_rectangle(_box(s, 0.195, 0.660, 0.685, 0.765), radius=s * 0.035, fill=_WHITE)
    # Plus badge on upper-right
    draw.rounded_rectangle(_box(s, 0.690, 0.295, 0.750, 0.505), radius=s * 0.018, fill=_WHITE)
    draw.rounded_rectangle(_box(s, 0.615, 0.370, 0.825, 0.430), radius=s * 0.018, fill=_WHITE)


def _draw_newsapp(draw: ImageDraw.ImageDraw, s: float, bg: tuple[int, int, int]) -> None:
    """Blue Tencent News newspaper icon."""
    draw.rounded_rectangle(_box(s, 0.220, 0.225, 0.780, 0.775), radius=s * 0.055, fill=_WHITE)
    # Headline photo box + right summary bars + bottom full-width bars
    draw.rounded_rectangle(_box(s, 0.290, 0.305, 0.500, 0.505), radius=s * 0.022, fill=bg)
    draw.rounded_rectangle(_box(s, 0.545, 0.315, 0.710, 0.370), radius=s * 0.018, fill=bg)
    draw.rounded_rectangle(_box(s, 0.545, 0.425, 0.710, 0.480), radius=s * 0.018, fill=bg)
    draw.rounded_rectangle(_box(s, 0.290, 0.565, 0.710, 0.620), radius=s * 0.018, fill=bg)
    draw.rounded_rectangle(_box(s, 0.290, 0.660, 0.600, 0.715), radius=s * 0.018, fill=bg)


def _draw_mphelper(draw: ImageDraw.ImageDraw, s: float, bg: tuple[int, int, int]) -> None:
    """Green Official Accounts Security Helper shield-check icon."""
    shield = [
        _pt(s, 0.500, 0.190),
        _pt(s, 0.765, 0.285),
        _pt(s, 0.750, 0.535),
        _pt(s, 0.675, 0.680),
        _pt(s, 0.500, 0.805),
        _pt(s, 0.325, 0.680),
        _pt(s, 0.250, 0.535),
        _pt(s, 0.235, 0.285),
    ]
    draw.polygon(shield, fill=_WHITE)
    # Checkmark carved out in background color
    draw.line(
        [_pt(s, 0.385, 0.505), _pt(s, 0.470, 0.590), _pt(s, 0.635, 0.410)],
        fill=bg,
        width=max(2, int(round(s * 0.062))),
        joint="curve",
    )


def _draw_qqmail(draw: ImageDraw.ImageDraw, s: float, bg: tuple[int, int, int]) -> None:
    """Blue QQ Mail envelope icon."""
    draw.rounded_rectangle(_box(s, 0.200, 0.285, 0.800, 0.715), radius=s * 0.050, fill=_WHITE)
    draw.line(
        [_pt(s, 0.230, 0.320), _pt(s, 0.500, 0.535), _pt(s, 0.770, 0.320)],
        fill=bg,
        width=max(2, int(round(s * 0.044))),
        joint="curve",
    )


def _draw_medianote(draw: ImageDraw.ImageDraw, s: float, bg: tuple[int, int, int]) -> None:
    """Green Voice Notes microphone icon."""
    # Microphone capsule
    draw.rounded_rectangle(_box(s, 0.405, 0.215, 0.595, 0.545), radius=s * 0.095, fill=_WHITE)
    # U-cradle arc
    draw.arc(
        _box(s, 0.315, 0.355, 0.685, 0.645),
        start=0,
        end=180,
        fill=_WHITE,
        width=max(2, int(round(s * 0.048))),
    )
    # Stem & base
    draw.rounded_rectangle(_box(s, 0.476, 0.630, 0.524, 0.755), radius=s * 0.015, fill=_WHITE)
    draw.rounded_rectangle(_box(s, 0.375, 0.735, 0.625, 0.785), radius=s * 0.025, fill=_WHITE)
    # Subtle grill lines on capsule
    for y in (0.325, 0.400):
        draw.rounded_rectangle(_box(s, 0.445, y, 0.555, y + 0.024), radius=s * 0.010, fill=bg)


_SYSTEM_AVATAR_SPECS: dict[str, tuple[tuple[int, int, int], Callable[[ImageDraw.ImageDraw, float, tuple[int, int, int]], None]]] = {
    "notifymessage": (_COLOR_NOTIFY_ORANGE, _draw_notifymessage),
    "filehelper": (_COLOR_FILEHELPER_GREEN, _draw_filehelper),
    "weixin": (_COLOR_WECHAT_GREEN, _draw_weixin),
    "brandsessionholder": (_COLOR_WECHAT_BLUE, _draw_brandsessionholder),
    "brandservicesessionholder": (_COLOR_SERVICE_BLUE, _draw_brandservicesessionholder),
    "fmessage": (_COLOR_FRIENDS_ORANGE, _draw_fmessage),
    "newsapp": (_COLOR_WECHAT_BLUE, _draw_newsapp),
    "mphelper": (_COLOR_WECHAT_GREEN, _draw_mphelper),
    "qqmail": (_COLOR_WECHAT_BLUE, _draw_qqmail),
    "medianote": (_COLOR_WECHAT_GREEN, _draw_medianote),
}


def _canonical_system_id(wx_id: str) -> str:
    clean = (wx_id or "").strip().lower()
    if not clean:
        return ""
    return _ALIASES.get(clean, clean)


def has_builtin_system_avatar(wx_id: str) -> bool:
    """Return True if `wx_id` has a builtin fallback system icon."""
    return _canonical_system_id(wx_id) in _SYSTEM_AVATAR_SPECS


@functools.lru_cache(maxsize=32)
def _render_cached(canonical_id: str, size: int) -> bytes:
    from PIL import Image, ImageDraw

    bg, drawer = _SYSTEM_AVATAR_SPECS[canonical_id]
    # 2x supersampling for crisp anti-aliased vector edges
    hi = max(128, int(size)) * 2
    img = Image.new("RGB", (hi, hi), bg)
    draw = ImageDraw.Draw(img)
    drawer(draw, float(hi), bg)
    out_img = img.resize((size, size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    out_img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_builtin_system_avatar(wx_id: str, *, size: int = 512) -> bytes | None:
    """Render a cached `size x size` RGB PNG fallback icon for known WeChat system sessions."""
    canonical = _canonical_system_id(wx_id)
    if canonical not in _SYSTEM_AVATAR_SPECS:
        return None
    target_size = max(64, min(1024, int(size)))
    return _render_cached(canonical, target_size)
