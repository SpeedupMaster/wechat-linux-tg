"""Pure-Pillow pixel/template fallbacks for WeChat UI controls (< 15 MiB, zero OpenCV/OCR)."""

from __future__ import annotations

import io
from collections.abc import Sequence

from PIL import Image, ImageChops


def find_orange_payment_bubble_pillow(
    screen_png: bytes,
    *,
    viewport: tuple[int, int, int, int] = (320, 95, 1240, 615),
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating the bottom-most WeChat orange (#FA9D3B) payment card bubble."""
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    left = max(0, min(w - 1, viewport[0]))
    top = max(0, min(h - 1, viewport[1]))
    right = max(left + 1, min(w, viewport[2]))
    bottom = max(top + 1, min(h, viewport[3]))
    raw = img.tobytes()

    step = 4
    matching_rows: list[tuple[int, int, int, int]] = []  # (y, min_x, max_x, count)
    for y in range(top, bottom, step):
        row_off = y * w * 3
        xs: list[int] = []
        for x in range(left, right, step):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if r >= 215 and 125 <= g <= 185 and 30 <= b <= 105 and (r - g) >= 50 and (g - b) >= 45:
                xs.append(x)
        if len(xs) >= 12 and (xs[-1] - xs[0]) >= 100:
            matching_rows.append((y, xs[0], xs[-1], len(xs)))

    if len(matching_rows) < 8:
        return None

    clusters: list[list[tuple[int, int, int, int]]] = []
    cur: list[tuple[int, int, int, int]] = [matching_rows[0]]
    for row_info in matching_rows[1:]:
        if row_info[0] - cur[-1][0] <= step * 3:
            cur.append(row_info)
        else:
            clusters.append(cur)
            cur = [row_info]
    clusters.append(cur)

    valid_clusters = [c for c in clusters if (c[-1][0] - c[0][0]) >= 36]
    if not valid_clusters:
        return None
    chosen = valid_clusters[-1]
    mid_y = (chosen[0][0] + chosen[-1][0]) // 2
    min_x = min(r[1] for r in chosen)
    max_x = max(r[2] for r in chosen)
    return ((min_x + max_x) // 2, mid_y)


def find_payment_modal_button_pillow(screen_png: bytes, *, kind: str) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating green '收款' button or gold circular '開' button in centered modal."""
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    left, top = int(w * 0.25), int(h * 0.25)
    right, bottom = int(w * 0.75), int(h * 0.88)
    raw = img.tobytes()

    xs_all: list[int] = []
    ys_all: list[int] = []
    for y in range(top, bottom, 3):
        row_off = y * w * 3
        for x in range(left, right, 3):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if kind == "transfer":
                # WeChat primary green (#07C160)
                if g >= 165 and r <= 50 and b <= 125 and (g - r) >= 120:
                    xs_all.append(x)
                    ys_all.append(y)
            else:
                # WeChat red-packet gold '開' button (#EBCD9A)
                if r >= 205 and 175 <= g <= 225 and 115 <= b <= 175 and (r - b) >= 40:
                    xs_all.append(x)
                    ys_all.append(y)

    if len(xs_all) < 35:
        return None
    cx = sum(xs_all) // len(xs_all)
    cy = sum(ys_all) // len(ys_all)
    return (cx, cy)


def _is_outgoing_green_bubble_rgb(r: int, g: int, b: int) -> bool:
    """Match WeChat 4.x outgoing green bubbles across 4.1.13 sRGB (#A6F29C/#B1F3A8), classic (#95EC69), and dark (#2AAE67)."""
    if g >= 185 and 75 <= r <= 195 and 60 <= b <= 185 and (g - r) >= 38 and (g - b) >= 45:
        return True
    if 150 <= g <= 215 and 25 <= r <= 85 and 75 <= b <= 140 and (g - r) >= 95 and (g - b) >= 45:
        return True
    return False


def _is_chat_fg_pixel(
    r: int,
    g: int,
    b: int,
    bg_r: int,
    bg_g: int,
    bg_b: int,
    *,
    diff_thresh: int = 12,
) -> bool:
    """Return True if pixel `(r, g, b)` belongs to a chat bubble/photo rather than flat pane background."""
    if (
        abs(r - bg_r) >= diff_thresh
        or abs(g - bg_g) >= diff_thresh
        or abs(b - bg_b) >= diff_thresh
    ):
        return True
    # WeChat 4.1.13 light chat pane uses `#FAFAFA` (250, 250, 250) while incoming bubbles are pure `#FFFFFF`
    if (
        244 <= bg_r <= 251
        and 244 <= bg_g <= 251
        and 244 <= bg_b <= 251
        and r >= 253
        and g >= 253
        and b >= 253
    ):
        return True
    return False


def find_outgoing_bubble_pillow(
    screen_png: bytes,
    *,
    outbound_offset: int = 0,
    viewport: tuple[int, int, int, int] | None = None,
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating the N-th from bottom WeChat green (#95EC69 / #A6F29C) self-sent bubble."""
    if not screen_png:
        return None
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    if viewport is not None:
        vp_l, vp_t, vp_r, vp_b = viewport
        vp_w = max(200, vp_r - vp_l)
        left = max(0, min(w - 1, vp_l + int(vp_w * 0.25)))
        right = max(left + 1, min(w, vp_r - 48))
        top = max(0, min(h - 1, vp_t))
        bottom = max(top + 1, min(h, vp_b))
    else:
        left = max(0, int(w * 0.45))
        right = max(left + 1, min(w, w - 48 if w >= 240 else int(w * 0.94)))
        top = max(0, int(h * 0.10))
        bottom = min(h, int(h * 0.825))
    raw = img.tobytes()

    step = 3
    max_gap = 27  # bridges dark duration text & speaker wave icon inside a short green voice bubble
    matching_rows: list[tuple[int, int, int]] = []
    for y in range(top, bottom, step):
        row_off = y * w * 3
        xs: list[int] = []
        for x in range(left, right, step):
            idx = row_off + x * 3
            if _is_outgoing_green_bubble_rgb(raw[idx], raw[idx + 1], raw[idx + 2]):
                xs.append(x)
        if len(xs) < 6:
            continue

        best_seg: tuple[int, int] | None = None
        seg_start = xs[0]
        seg_prev = xs[0]
        for x in xs[1:]:
            if x - seg_prev <= max_gap:
                seg_prev = x
            else:
                if (seg_prev - seg_start) >= 24 and (
                    best_seg is None or (seg_prev - seg_start) >= (best_seg[1] - best_seg[0])
                ):
                    best_seg = (seg_start, seg_prev)
                seg_start = x
                seg_prev = x
        if (seg_prev - seg_start) >= 24 and (
            best_seg is None or (seg_prev - seg_start) >= (best_seg[1] - best_seg[0])
        ):
            best_seg = (seg_start, seg_prev)

        if best_seg is not None:
            matching_rows.append((y, best_seg[0], best_seg[1]))

    if len(matching_rows) < 6:
        return None

    clusters: list[list[tuple[int, int, int]]] = []
    cur: list[tuple[int, int, int]] = [matching_rows[0]]
    for row_info in matching_rows[1:]:
        if row_info[0] - cur[-1][0] <= step * 3:
            cur.append(row_info)
        else:
            clusters.append(cur)
            cur = [row_info]
    clusters.append(cur)

    valid = [c for c in clusters if (c[-1][0] - c[0][0]) >= 18]
    if not valid:
        return None

    idx = len(valid) - 1 - max(0, int(outbound_offset))
    if not (0 <= idx < len(valid)):
        return None
    chosen = valid[idx]
    mid_y = (chosen[0][0] + chosen[-1][0]) // 2
    min_x = min(r[1] for r in chosen)
    max_x = max(r[2] for r in chosen)
    return ((min_x + max_x) // 2, mid_y)


def find_voice_bubble_pillow(
    screen_png: bytes,
    *,
    is_outbound: bool,
    side_offset: int = 0,
    viewport: tuple[int, int, int, int] | None = None,
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating the N-th from bottom incoming white (#FFFFFF) or outgoing green bubble."""
    if not screen_png:
        return None
    if is_outbound:
        return find_outgoing_bubble_pillow(screen_png, outbound_offset=side_offset, viewport=viewport)

    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    if viewport is not None:
        vp_l, vp_t, vp_r, vp_b = viewport
        vp_w = max(200, vp_r - vp_l)
        left = max(0, min(w - 1, vp_l + 60))
        right = max(left + 1, min(w, vp_l + int(vp_w * 0.56)))
        top = max(0, min(h - 1, vp_t))
        bottom = max(top + 1, min(h, vp_b))
    else:
        left = max(0, int(w * 0.29))
        right = min(w, int(w * 0.62))
        top = max(0, int(h * 0.10))
        bottom = min(h, int(h * 0.825))
    raw = img.tobytes()

    step = 3
    max_gap = 27  # bridges dark speaker wave icon inside a white voice bubble
    matching_rows: list[tuple[int, int, int]] = []
    for y in range(top, bottom, step):
        row_off = y * w * 3
        xs: list[int] = []
        for x in range(left, right, step):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if r >= 252 and g >= 252 and b >= 252:
                xs.append(x)
        if len(xs) < 8:
            continue

        best_seg: tuple[int, int] | None = None
        seg_start = xs[0]
        seg_prev = xs[0]
        for x in xs[1:]:
            if x - seg_prev <= max_gap:
                seg_prev = x
            else:
                if (seg_prev - seg_start) >= 42 and (
                    best_seg is None or (seg_prev - seg_start) > (best_seg[1] - best_seg[0])
                ):
                    best_seg = (seg_start, seg_prev)
                seg_start = x
                seg_prev = x
        if (seg_prev - seg_start) >= 42 and (
            best_seg is None or (seg_prev - seg_start) > (best_seg[1] - best_seg[0])
        ):
            best_seg = (seg_start, seg_prev)

        if best_seg is not None:
            matching_rows.append((y, best_seg[0], best_seg[1]))

    if len(matching_rows) < 5:
        return None

    clusters: list[list[tuple[int, int, int]]] = []
    cur: list[tuple[int, int, int]] = [matching_rows[0]]
    for row_info in matching_rows[1:]:
        if row_info[0] - cur[-1][0] <= step * 3:
            cur.append(row_info)
        else:
            clusters.append(cur)
            cur = [row_info]
    clusters.append(cur)

    valid = [c for c in clusters if (c[-1][0] - c[0][0]) >= 18]
    if not valid:
        return None

    idx = len(valid) - 1 - max(0, int(side_offset))
    if not (0 <= idx < len(valid)):
        return None
    chosen = valid[idx]
    mid_y = (chosen[0][0] + chosen[-1][0]) // 2
    min_x = min(r[1] for r in chosen)
    max_x = max(r[2] for r in chosen)
    return ((min_x + max_x) // 2, mid_y)


def find_chat_bubble_pillow(
    screen_png: bytes,
    *,
    is_outbound: bool,
    side_offset: int = 0,
    viewport: tuple[int, int, int, int] | None = None,
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating incoming white (#FFFFFF) or outgoing green (#95EC69) message bubbles."""
    return find_voice_bubble_pillow(
        screen_png,
        is_outbound=is_outbound,
        side_offset=side_offset,
        viewport=viewport,
    )


def _estimate_chat_bg_rgb(
    raw: bytes,
    w: int,
    h: int,
    pane: tuple[int, int, int, int],
) -> tuple[int, int, int]:
    """Estimate flat WeChat chat pane background RGB (light #EDEDED/#F5F5F5 or dark #191919) via quantized mode."""
    p_left = max(0, min(w - 1, pane[0]))
    p_top = max(0, min(h - 1, pane[1]))
    p_right = max(p_left + 1, min(w, pane[2]))
    p_bottom = max(p_top + 1, min(h, pane[3]))

    x0 = min(p_right - 1, p_left + 64)
    x1 = max(x0 + 1, p_right - 64)
    y0 = min(p_bottom - 1, p_top + 6)
    y1 = max(y0 + 1, p_bottom - 6)

    buckets: dict[tuple[int, int, int], list[int]] = {}
    step_x = max(4, (x1 - x0) // 32)
    step_y = max(4, (y1 - y0) // 36)
    gutter_start = x0 + ((x1 - x0) // 2)

    for y in range(y0, y1, step_y):
        row_off = y * w * 3
        for x in range(x0, x1, step_x):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            key = (r >> 2, g >> 2, b >> 2)
            weight = 2 if x >= gutter_start else 1
            acc = buckets.get(key)
            if acc is None:
                buckets[key] = [weight, r * weight, g * weight, b * weight]
            else:
                acc[0] += weight
                acc[1] += r * weight
                acc[2] += g * weight
                acc[3] += b * weight

    if not buckets:
        return (237, 237, 237)
    best = max(buckets.values(), key=lambda item: item[0])
    cnt = max(1, best[0])
    return (best[1] // cnt, best[2] // cnt, best[3] // cnt)


def _count_fg_pixels_in_box(
    raw: bytes,
    w: int,
    h: int,
    box: tuple[int, int, int, int],
    bg: tuple[int, int, int],
    *,
    diff_thresh: int = 12,
    step: int = 2,
) -> int:
    x0 = max(0, min(w - 1, box[0]))
    y0 = max(0, min(h - 1, box[1]))
    x1 = max(x0 + 1, min(w, box[2]))
    y1 = max(y0 + 1, min(h, box[3]))
    bg_r, bg_g, bg_b = bg
    hits = 0
    for y in range(y0, y1, step):
        row_off = y * w * 3
        for x in range(x0, x1, step):
            idx = row_off + x * 3
            if (
                abs(raw[idx] - bg_r) >= diff_thresh
                or abs(raw[idx + 1] - bg_g) >= diff_thresh
                or abs(raw[idx + 2] - bg_b) >= diff_thresh
            ):
                hits += 1
    return hits


def refine_bubble_point_in_rows_pillow(
    screen_png: bytes,
    row_bounds_list: Sequence[tuple[int, int, int, int]],
    *,
    is_outbound: bool,
    side_offset: int = 0,
    total_offset: int = 0,
    pane_bounds: tuple[int, int, int, int] | None = None,
) -> tuple[int, tuple[int, int]] | None:
    """Classify full-width AT-SPI message rows by avatar side and refine the exact bubble/photo center `(row_idx, (cx, cy))`."""
    if not screen_png or not row_bounds_list:
        return None
    try:
        img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    except Exception:
        return None
    w, h = img.size
    raw = img.tobytes()

    if pane_bounds is not None:
        pane = pane_bounds
    else:
        min_rx = min(r[0] for r in row_bounds_list)
        min_ry = min(r[1] for r in row_bounds_list)
        max_rr = max(r[0] + r[2] for r in row_bounds_list)
        max_rb = max(r[1] + r[3] for r in row_bounds_list)
        pane = (min_rx, min_ry, max_rr, max_rb)

    bg = _estimate_chat_bg_rgb(raw, w, h, pane)
    p_left, p_top, p_right, p_bottom = pane
    p_w = max(200, p_right - p_left)

    classified: list[tuple[int, tuple[int, int, int, int], str]] = []
    for idx, rb in enumerate(row_bounds_list):
        rx, ry, rw, rh = rb
        eff_l = max(rx, p_left)
        eff_r = min(rx + rw, p_right)
        av_y0 = max(p_top, ry + 4)
        av_y1 = min(p_bottom, ry + min(rh - 4, 72))
        if av_y1 <= av_y0 + 8:
            continue
        left_av = _count_fg_pixels_in_box(raw, w, h, (eff_l + 10, av_y0, eff_l + 60, av_y1), bg)
        right_av = _count_fg_pixels_in_box(raw, w, h, (eff_r - 60, av_y0, eff_r - 10, av_y1), bg)
        if left_av >= 14 and right_av < 14:
            side = "left"
        elif right_av >= 14 and left_av < 14:
            side = "right"
        else:
            side = "unknown"
        classified.append((idx, rb, side))

    want_side = "right" if is_outbound else "left"
    side_matches = [(idx, rb) for idx, rb, side in classified if side == want_side]
    chosen_pair: tuple[int, tuple[int, int, int, int]] | None = None
    if side_matches:
        pos = len(side_matches) - 1 - max(0, int(side_offset))
        if 0 <= pos < len(side_matches):
            chosen_pair = side_matches[pos]
    if chosen_pair is None:
        user_rows = [(idx, rb) for idx, rb, side in classified if side in {"left", "right"}]
        pool = user_rows if user_rows else [(idx, rb) for idx, rb in enumerate(row_bounds_list)]
        pos = len(pool) - 1 - max(0, int(total_offset))
        if 0 <= pos < len(pool):
            chosen_pair = pool[pos]
    if chosen_pair is None:
        return None

    row_idx, (rx, ry, rw, rh) = chosen_pair
    eff_l = max(rx, p_left)
    eff_r = min(rx + rw, p_right)
    top_inset = 22 if (not is_outbound and rh >= 76) else 6
    scan_y0 = max(0, p_top, ry + top_inset)
    scan_y1 = min(h, p_bottom, ry + rh - 6)
    if not is_outbound:
        scan_x0 = max(0, eff_l + 64)
        scan_x1 = min(w, eff_l + int(p_w * 0.56))
    else:
        scan_x0 = max(0, eff_r - int(p_w * 0.56))
        scan_x1 = min(w, eff_r - 64)

    if scan_x1 <= scan_x0 + 20 or scan_y1 <= scan_y0 + 14:
        return None

    bg_r, bg_g, bg_b = bg
    fg_rows: list[tuple[int, int, int]] = []
    for y in range(scan_y0, scan_y1, 2):
        row_off = y * w * 3
        xs: list[int] = []
        for x in range(scan_x0, scan_x1, 2):
            idx_px = row_off + x * 3
            if _is_chat_fg_pixel(raw[idx_px], raw[idx_px + 1], raw[idx_px + 2], bg_r, bg_g, bg_b):
                xs.append(x)
        if len(xs) >= 7 and (xs[-1] - xs[0]) >= 24:
            fg_rows.append((y, xs[0], xs[-1]))

    if len(fg_rows) < 6:
        return None

    min_x = min(item[1] for item in fg_rows)
    max_x = max(item[2] for item in fg_rows)
    mid_y = (fg_rows[0][0] + fg_rows[-1][0]) // 2
    return (row_idx, ((min_x + max_x) // 2, mid_y))


def find_media_bubble_pillow(
    screen_png: bytes,
    *,
    is_outbound: bool,
    side_offset: int = 0,
    viewport: tuple[int, int, int, int] | None = None,
) -> tuple[int, int] | None:
    """Pure-Pillow background-difference locator for ANY incoming/outgoing bubble (including non-white photos & videos)."""
    if not screen_png:
        return None
    try:
        img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    except Exception:
        return None
    w, h = img.size
    pane = viewport if viewport is not None else (int(w * 0.235), int(h * 0.10), w, int(h * 0.825))
    p_left = max(0, min(w - 1, pane[0]))
    p_top = max(0, min(h - 1, pane[1]))
    p_right = max(p_left + 1, min(w, pane[2]))
    p_bottom = max(p_top + 1, min(h, pane[3]))
    p_w = max(200, p_right - p_left)

    raw = img.tobytes()
    bg_r, bg_g, bg_b = _estimate_chat_bg_rgb(raw, w, h, (p_left, p_top, p_right, p_bottom))

    if not is_outbound:
        scan_x0 = max(0, p_left + 64)
        scan_x1 = min(w, p_left + int(p_w * 0.54))
    else:
        scan_x0 = max(0, p_right - int(p_w * 0.54))
        scan_x1 = min(w, p_right - 64)

    if scan_x1 <= scan_x0 + 36:
        return None

    step = 2
    max_gap = 28
    matching_rows: list[tuple[int, int, int]] = []
    for y in range(p_top + 4, p_bottom - 2, step):
        row_off = y * w * 3
        xs: list[int] = []
        for x in range(scan_x0, scan_x1, step):
            idx_px = row_off + x * 3
            if _is_chat_fg_pixel(raw[idx_px], raw[idx_px + 1], raw[idx_px + 2], bg_r, bg_g, bg_b):
                xs.append(x)
        if len(xs) < 8:
            continue

        segments: list[tuple[int, int]] = []
        seg_start = xs[0]
        seg_prev = xs[0]
        for x in xs[1:]:
            if x - seg_prev <= max_gap:
                seg_prev = x
            else:
                if (seg_prev - seg_start) >= 32:
                    segments.append((seg_start, seg_prev))
                seg_start = x
                seg_prev = x
        if (seg_prev - seg_start) >= 32:
            segments.append((seg_start, seg_prev))

        anchored = [
            seg
            for seg in segments
            if (seg[0] <= p_left + 120 if not is_outbound else seg[1] >= p_right - 120)
        ]
        if anchored:
            best_seg = max(anchored, key=lambda seg: seg[1] - seg[0])
            matching_rows.append((y, best_seg[0], best_seg[1]))

    if len(matching_rows) < 7:
        return None

    clusters: list[list[tuple[int, int, int]]] = []
    cur: list[tuple[int, int, int]] = [matching_rows[0]]
    for row_info in matching_rows[1:]:
        if row_info[0] - cur[-1][0] <= step * 3:
            cur.append(row_info)
        else:
            clusters.append(cur)
            cur = [row_info]
    clusters.append(cur)

    # Minimum height 22px admits 30..32px voice/text bubbles while filtering ~14px group nickname headers
    valid = [c for c in clusters if (c[-1][0] - c[0][0]) >= 22]
    if not valid:
        return None

    idx = len(valid) - 1 - max(0, int(side_offset))
    if not (0 <= idx < len(valid)):
        return None
    chosen = valid[idx]
    mid_y = (chosen[0][0] + chosen[-1][0]) // 2
    min_x = min(r[1] for r in chosen)
    max_x = max(r[2] for r in chosen)
    return ((min_x + max_x) // 2, mid_y)


def _exact_similarity(screen_gray: Image.Image, template_gray: Image.Image, x: int, y: int) -> float:
    tw, th = template_gray.size
    crop = screen_gray.crop((x, y, x + tw, y + th))
    diff = ImageChops.difference(crop, template_gray)
    hist = diff.histogram()
    total_pixels = tw * th
    if total_pixels <= 0:
        return 0.0
    weighted_sum = sum(val * count for val, count in enumerate(hist))
    return 1.0 - (weighted_sum / (255.0 * total_pixels))


def match_template_pillow(
    screen_png: bytes,
    template_png: bytes,
    threshold: float = 0.92,
) -> tuple[int, int] | None:
    """Lightweight pure-Pillow pixel template matcher (< 15 MiB, zero OpenCV/YOLO/OCR).

    Returns (center_x, center_y) of the best match with similarity >= threshold, or None.
    """
    screen_img = Image.open(io.BytesIO(screen_png)).convert("L")
    tmpl_img = Image.open(io.BytesIO(template_png)).convert("L")
    sw, sh = screen_img.size
    tw, th = tmpl_img.size

    if tw <= 0 or th <= 0 or tw > sw or th > sh:
        return None

    screen_buf = screen_img.tobytes()
    tmpl_buf = tmpl_img.tobytes()

    xs = sorted({0, tw // 4, tw // 2, (3 * tw) // 4, tw - 1})
    ys = sorted({0, th // 4, th // 2, (3 * th) // 4, th - 1})
    probes: list[tuple[int, int, int]] = []
    for py in ys:
        for px in xs:
            probes.append((px, py, tmpl_buf[py * tw + px]))
            if len(probes) >= 9:
                break
        if len(probes) >= 9:
            break

    max_allowed_mean_diff = (1.0 - threshold) * 255.0
    coarse_cutoff = len(probes) * max_allowed_mean_diff * 2.5 + len(probes) * 6.0

    stride = 2 if (sw * sh) > 100_000 else 1
    max_x = sw - tw
    max_y = sh - th

    coarse_hits: list[tuple[float, int, int]] = []
    for y in range(0, max_y + 1, stride):
        row_base = y * sw
        for x in range(0, max_x + 1, stride):
            err = 0
            for px, py, tv in probes:
                sv = screen_buf[row_base + py * sw + (x + px)]
                err += sv - tv if sv >= tv else tv - sv
                if err > coarse_cutoff:
                    break
            else:
                coarse_hits.append((float(err), x, y))

    if not coarse_hits:
        return None

    coarse_hits.sort(key=lambda item: item[0])
    evaluated: set[tuple[int, int]] = set()
    best_score = -1.0
    best_pos: tuple[int, int] | None = None

    for _, cx, cy in coarse_hits[:64]:
        offsets = range(-stride, stride + 1) if stride > 1 else (0,)
        for dy in offsets:
            ny = cy + dy
            if ny < 0 or ny > max_y:
                continue
            for dx in offsets:
                nx = cx + dx
                if nx < 0 or nx > max_x or (nx, ny) in evaluated:
                    continue
                evaluated.add((nx, ny))
                score = _exact_similarity(screen_img, tmpl_img, nx, ny)
                if score > best_score:
                    best_score = score
                    best_pos = (nx, ny)
                if best_score >= 0.9999:
                    return (nx + tw // 2, ny + th // 2)

    if best_pos is not None and best_score >= threshold:
        return (best_pos[0] + tw // 2, best_pos[1] + th // 2)
    return None


def _is_voip_accept_green_rgb(r: int, g: int, b: int) -> bool:
    """Match WeChat 4.x / 4.1.13 VoIP Accept greens (#07C160, #2AAE67, #4CD964) while excluding pastel bubbles."""
    return g >= 150 and r <= 95 and b <= 145 and (g - r) >= 80 and (g - b) >= 40


def _is_voip_hangup_red_rgb(r: int, g: int, b: int) -> bool:
    """Match WeChat 4.x / 4.1.13 VoIP Reject/Hangup reds (#FA5151, #F43530, #FF3B30)."""
    return r >= 185 and g <= 110 and b <= 115 and (r - g) >= 95 and (r - b) >= 90


def _cluster_voip_color_points(
    pts: Sequence[tuple[int, int]],
    *,
    step: int,
    cell_size: int = 9,
) -> list[tuple[int, int, int, int, int]]:
    """Cluster sampled `(x, y)` color hits into `(x0, y0, x1, y1, count)` button bounding boxes."""
    if not pts:
        return []
    cells: dict[tuple[int, int], list[int]] = {}
    for x, y in pts:
        key = (x // cell_size, y // cell_size)
        acc = cells.get(key)
        if acc is None:
            cells[key] = [x, y, x, y, 1]
        else:
            if x < acc[0]:
                acc[0] = x
            if y < acc[1]:
                acc[1] = y
            if x > acc[2]:
                acc[2] = x
            if y > acc[3]:
                acc[3] = y
            acc[4] += 1

    visited: set[tuple[int, int]] = set()
    min_hits = max(6, 36 // max(1, step * step))
    clusters: list[tuple[int, int, int, int, int]] = []
    for start_key in cells:
        if start_key in visited:
            continue
        visited.add(start_key)
        queue = [start_key]
        x0, y0, x1, y1, total = cells[start_key]
        while queue:
            cx, cy = queue.pop()
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    nk = (cx + dx, cy + dy)
                    if nk in cells and nk not in visited:
                        visited.add(nk)
                        queue.append(nk)
                        nx0, ny0, nx1, ny1, nc = cells[nk]
                        if nx0 < x0:
                            x0 = nx0
                        if ny0 < y0:
                            y0 = ny0
                        if nx1 > x1:
                            x1 = nx1
                        if ny1 > y1:
                            y1 = ny1
                        total += nc

        cw = (x1 - x0) + step
        ch = (y1 - y0) + step
        if total < min_hits or not (20 <= cw <= 180 and 20 <= ch <= 115):
            continue
        ratio = cw / max(1, ch)
        if not (0.55 <= ratio <= 4.2):
            continue
        clusters.append((x0, y0, x1, y1, total))
    return clusters


def _scan_voip_clusters_in_box(
    raw: bytes,
    w: int,
    h: int,
    scan_box: tuple[int, int, int, int],
    *,
    step: int,
) -> tuple[list[tuple[int, int, int, int, int]], list[tuple[int, int, int, int, int]]]:
    left = max(0, min(w - 1, scan_box[0]))
    top = max(0, min(h - 1, scan_box[1]))
    right = max(left + 1, min(w, scan_box[2]))
    bottom = max(top + 1, min(h, scan_box[3]))
    green_pts: list[tuple[int, int]] = []
    red_pts: list[tuple[int, int]] = []
    for y in range(top, bottom, step):
        row_off = y * w * 3
        for x in range(left, right, step):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if _is_voip_accept_green_rgb(r, g, b):
                green_pts.append((x, y))
            elif _is_voip_hangup_red_rgb(r, g, b):
                red_pts.append((x, y))
    return (
        _cluster_voip_color_points(green_pts, step=step),
        _cluster_voip_color_points(red_pts, step=step),
    )


def find_voip_action_buttons_pillow(
    screen_png: bytes,
    *,
    bounds: tuple[int, int, int, int] | None = None,
) -> dict[str, tuple[int, int] | None]:
    """Pure-Pillow fallback locating circular green Accept (#07C160) & red Hangup/Reject (#FA5151) buttons.

    Uses connected-component clustering and Red+Green horizontal-row pairing so compact top-right
    incoming-call banners (`y=8..100`), WeChat 4.1.13 sRGB buttons, and noisy chat/video backgrounds
    never clip or skew the button centers.
    """
    if not screen_png:
        return {"accept": None, "hangup": None}
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    has_box = bool(bounds and bounds[2] > 0 and bounds[3] > 0)
    bx, by, bw, bh = bounds if has_box and bounds is not None else (0, 0, w, h)
    is_full_desktop = (not has_box) or (w >= 640 and h >= 480 and bw >= (w - 24) and bh >= (h - 24))
    is_compact_banner = has_box and not is_full_desktop and (bh < 260 or (bw * bh) < 120_000)

    raw = img.tobytes()
    if is_compact_banner:
        step = 1
        green_clusters, red_clusters = _scan_voip_clusters_in_box(
            raw,
            w,
            h,
            (bx + 1, by + 1, bx + bw - 1, by + bh - 1),
            step=step,
        )
    elif is_full_desktop:
        step = 2 if (w * h) > 250_000 else 1
        green_clusters, red_clusters = _scan_voip_clusters_in_box(
            raw,
            w,
            h,
            (2, 2, w - 2, h - 2),
            step=step,
        )
    else:
        step = 2 if (bw * bh) > 160_000 else 1
        green_clusters, red_clusters = _scan_voip_clusters_in_box(
            raw,
            w,
            h,
            (bx + 2, by + int(bh * 0.30), bx + bw - 2, by + bh - 2),
            step=step,
        )
        if not green_clusters and not red_clusters:
            green_clusters, red_clusters = _scan_voip_clusters_in_box(
                raw,
                w,
                h,
                (bx + 2, by + 2, bx + bw - 2, by + bh - 2),
                step=step,
            )

    # 1. Highest-confidence match: horizontally aligned Red (Reject) + Green (Accept) button pair
    best_pair: tuple[tuple[int, int], tuple[int, int]] | None = None
    best_pair_score = -10**9
    for gx0, gy0, gx1, gy1, g_cnt in green_clusters:
        gw = (gx1 - gx0) + step
        gh = (gy1 - gy0) + step
        gcx = (gx0 + gx1) // 2
        gcy = (gy0 + gy1) // 2
        g_circular = 0.68 <= (gw / max(1, gh)) <= 1.48
        for rx0, ry0, rx1, ry1, r_cnt in red_clusters:
            rw = (rx1 - rx0) + step
            rh = (ry1 - ry0) + step
            rcx = (rx0 + rx1) // 2
            rcy = (ry0 + ry1) // 2
            if abs(gcy - rcy) > max(20, min(gh, rh) // 2):
                continue
            h_ratio = gh / max(1, rh)
            if not (0.55 <= h_ratio <= 1.80):
                continue
            dx = abs(gcx - rcx)
            if not (6 <= dx <= 480):
                continue
            r_circular = 0.68 <= (rw / max(1, rh)) <= 1.48
            score = (
                (400 if gcx > rcx else 0)
                + (250 if (g_circular and r_circular) else 0)
                - abs(gcy - rcy) * 8
                - abs(gh - rh) * 6
                + min(200, g_cnt + r_cnt)
            )
            if score > best_pair_score:
                best_pair_score = score
                best_pair = ((gcx, gcy), (rcx, rcy))

    if best_pair is not None:
        return {"accept": best_pair[0], "hangup": best_pair[1]}

    # 2. Single-button fallback (e.g. connected/dialing single Red Hangup circle, or single-button test screen)
    accept_center: tuple[int, int] | None = None
    circular_greens = [
        c
        for c in green_clusters
        if 20 <= ((c[2] - c[0]) + step) <= 104
        and 20 <= ((c[3] - c[1]) + step) <= 104
        and 0.68 <= (((c[2] - c[0]) + step) / max(1, (c[3] - c[1]) + step)) <= 1.48
    ]
    if circular_greens:
        best_g = max(circular_greens, key=lambda c: (c[4], c[1]))
        accept_center = ((best_g[0] + best_g[2]) // 2, (best_g[1] + best_g[3]) // 2)

    hangup_center: tuple[int, int] | None = None
    valid_reds = [
        c
        for c in red_clusters
        if 20 <= ((c[2] - c[0]) + step) <= 140
        and 20 <= ((c[3] - c[1]) + step) <= 104
    ]
    if valid_reds:
        best_r = max(
            valid_reds,
            key=lambda c: (
                1 if 0.68 <= (((c[2] - c[0]) + step) / max(1, (c[3] - c[1]) + step)) <= 1.48 else 0,
                c[4],
                c[1],
            ),
        )
        hangup_center = ((best_r[0] + best_r[2]) // 2, (best_r[1] + best_r[3]) // 2)

    return {"accept": accept_center, "hangup": hangup_center}


def is_valid_login_card_crop(png_bytes: bytes) -> bool:
    """Validate that a cropped WeChat login/QR PNG is neither blank/all-black nor garbled static noise."""
    if not png_bytes:
        return False
    try:
        with Image.open(io.BytesIO(png_bytes)) as opened:
            img = opened.convert("RGB")
    except Exception:
        return False

    w, h = img.size
    if w < 64 or h < 64:
        return False

    raw = img.tobytes()
    step_x = max(1, w // 96)
    step_y = max(1, h // 96)
    total = 0
    light_achromatic = 0
    dark_pixels = 0
    colorful_noise = 0

    for y in range(0, h, step_y):
        row_off = y * w * 3
        for x in range(0, w, step_x):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            total += 1
            hi = max(r, g, b)
            lo = min(r, g, b)
            chroma = hi - lo
            lum = (r * 77 + g * 150 + b * 29) >> 8
            if lum >= 175 and chroma <= 55:
                light_achromatic += 1
            if lum <= 115:
                dark_pixels += 1
            if chroma >= 65:
                # Allow WeChat green (#07C160) & muted link blue accents without flagging as static noise
                is_wx_green = g >= r + 40 and g >= b + 20
                is_link_blue = b >= r + 30 and g >= r
                if not is_wx_green and not is_link_blue:
                    colorful_noise += 1

    if total <= 0:
        return False
    light_ratio = light_achromatic / total
    dark_ratio = dark_pixels / total
    noise_ratio = colorful_noise / total
    return light_ratio >= 0.12 and dark_ratio >= 0.015 and noise_ratio <= 0.25


def find_login_window_pillow(screen_png: bytes) -> tuple[int, int, int, int] | None:
    """Locate the compact bright WeChat login card `(x, y, w, h)` directly on the dark X11 desktop."""
    if not screen_png:
        return None
    try:
        with Image.open(io.BytesIO(screen_png)) as opened:
            img = opened.convert("RGB")
    except Exception:
        return None

    w, h = img.size
    if w < 240 or h < 240:
        return None

    raw = img.tobytes()
    step = 4
    cols = (w + step - 1) // step
    rows = (h + step - 1) // step
    col_white = [0] * cols
    white_grid: list[bytearray] = []

    for gy in range(rows):
        y = gy * step
        row_off = y * w * 3
        row_flags = bytearray(cols)
        for gx in range(cols):
            x = gx * step
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if r >= 215 and g >= 215 and b >= 215 and (max(r, g, b) - min(r, g, b)) <= 35:
                row_flags[gx] = 1
                col_white[gx] += 1
        white_grid.append(row_flags)

    # A real WeChat login card (~240..520px wide, ~280..640px tall) has >= 120px of white pixels per column
    min_col_hits = max(20, 120 // step)
    best_band: tuple[int, int, int] | None = None  # (score, gx0, gx1)
    gx = 0
    while gx < cols:
        if col_white[gx] < min_col_hits:
            gx += 1
            continue
        start_gx = gx
        while gx < cols and col_white[gx] >= min_col_hits:
            gx += 1
        end_gx = gx - 1
        band_w = (end_gx - start_gx + 1) * step
        if 160 <= band_w <= 640:
            score = sum(col_white[start_gx : end_gx + 1])
            if best_band is None or score > best_band[0]:
                best_band = (score, start_gx, end_gx)

    if best_band is None:
        return None
    _, gx0, gx1 = best_band
    band_cols = max(1, gx1 - gx0 + 1)
    min_row_white = max(8, int(band_cols * 0.25))

    best_vband: tuple[int, int, int] | None = None  # (height, gy0, gy1)
    gy = 0
    while gy < rows:
        if sum(white_grid[gy][gx0 : gx1 + 1]) < min_row_white:
            gy += 1
            continue
        start_gy = gy
        while gy < rows and sum(white_grid[gy][gx0 : gx1 + 1]) >= min_row_white:
            gy += 1
        end_gy = gy - 1
        band_h = (end_gy - start_gy + 1) * step
        if 180 <= band_h <= 760:
            if best_vband is None or band_h > best_vband[0]:
                best_vband = (band_h, start_gy, end_gy)

    if best_vband is None:
        return None
    _, gy0, gy1 = best_vband
    bx = gx0 * step
    by = gy0 * step
    bw = min(w - bx, (gx1 - gx0 + 1) * step)
    bh = min(h - by, (gy1 - gy0 + 1) * step)
    if bw < 160 or bh < 180 or (bw >= w - 16 and bh >= h - 16):
        return None
    return (bx, by, bw, bh)


def _estimate_box_bg_rgb(
    raw: bytes,
    w: int,
    h: int,
    box: tuple[int, int, int, int],
) -> tuple[int, int, int]:
    x0 = max(0, min(w - 1, box[0]))
    y0 = max(0, min(h - 1, box[1]))
    x1 = max(x0 + 1, min(w, box[2]))
    y1 = max(y0 + 1, min(h, box[3]))
    buckets: dict[tuple[int, int, int], list[int]] = {}
    step_x = max(1, (x1 - x0) // 24)
    step_y = max(1, (y1 - y0) // 16)
    for y in range(y0, y1, step_y):
        row_off = y * w * 3
        for x in range(x0, x1, step_x):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            key = (r >> 2, g >> 2, b >> 2)
            acc = buckets.get(key)
            if acc is None:
                buckets[key] = [1, r, g, b]
            else:
                acc[0] += 1
                acc[1] += r
                acc[2] += g
                acc[3] += b
    if not buckets:
        return (255, 255, 255)
    best = max(buckets.values(), key=lambda item: item[0])
    cnt = max(1, best[0])
    return (best[1] // cnt, best[2] // cnt, best[3] // cnt)


def _scan_horizontal_fg_clusters(
    raw: bytes,
    w: int,
    h: int,
    box: tuple[int, int, int, int],
    bg: tuple[int, int, int],
    *,
    diff_thresh: int = 12,
    min_col_hits: int = 2,
    max_col_gap: int = 8,
) -> list[tuple[int, int, int, int, int]]:
    """Return `(x0, y0, x1_incl, y1_incl, fg_count)` foreground clusters inside `box`."""
    x0 = max(0, min(w - 1, box[0]))
    y0 = max(0, min(h - 1, box[1]))
    x1 = max(x0 + 1, min(w, box[2]))
    y1 = max(y0 + 1, min(h, box[3]))
    bg_r, bg_g, bg_b = bg

    active_cols: list[tuple[int, int, int, int]] = []  # (x, min_y, max_y, count)
    for x in range(x0, x1):
        col_min_y = y1
        col_max_y = y0 - 1
        hits = 0
        for y in range(y0, y1):
            idx = (y * w + x) * 3
            if (
                abs(raw[idx] - bg_r) >= diff_thresh
                or abs(raw[idx + 1] - bg_g) >= diff_thresh
                or abs(raw[idx + 2] - bg_b) >= diff_thresh
            ):
                hits += 1
                if y < col_min_y:
                    col_min_y = y
                if y > col_max_y:
                    col_max_y = y
        if hits >= min_col_hits:
            active_cols.append((x, col_min_y, col_max_y, hits))

    if not active_cols:
        return []

    groups: list[list[tuple[int, int, int, int]]] = [[active_cols[0]]]
    for col in active_cols[1:]:
        if col[0] - groups[-1][-1][0] <= max_col_gap:
            groups[-1].append(col)
        else:
            groups.append([col])

    clusters: list[tuple[int, int, int, int, int]] = []
    for grp in groups:
        cx0 = grp[0][0]
        cx1 = grp[-1][0]
        cy0 = min(c[1] for c in grp)
        cy1 = max(c[2] for c in grp)
        fg_total = sum(c[3] for c in grp)
        clusters.append((cx0, cy0, cx1, cy1, fg_total))
    return clusters


def find_voice_button_pillow(
    screen_png: bytes,
    *,
    send_bounds: tuple[int, int, int, int] | None = None,
    input_bounds: tuple[int, int, int, int] | None = None,
    window_bounds: tuple[int, int, int, int] | None = None,
) -> tuple[int, int] | None:
    """Pure-Pillow locator for WeChat 4.1.13+ composer `[🎙️]` button immediately left of `[Send(S)]`.

    Returns `None` on dummy test screenshots (`<640x480`) and on WeChat `<4.1.13` where only `[Send(S)]`
    is rendered in the bottom-right composer action bar.
    """
    if not screen_png:
        return None
    try:
        with Image.open(io.BytesIO(screen_png)) as opened:
            img = opened.convert("RGB")
    except Exception:
        return None

    w, h = img.size
    if w < 640 or h < 480:
        return None
    raw = img.tobytes()

    if (
        window_bounds is not None
        and window_bounds[2] >= 640
        and window_bounds[3] >= 480
    ):
        win_x, win_y, win_w, win_h = window_bounds
    else:
        win_x, win_y, win_w, win_h = 0, 0, w, h
    win_right = min(w, win_x + win_w)
    win_bottom = min(h, win_y + win_h)

    # Branch A: Send(S) bounds known -> look immediately to the left of Send(S)
    if (
        send_bounds is not None
        and send_bounds[2] >= 24
        and send_bounds[3] >= 14
        and send_bounds[0] >= win_x + 340
        and send_bounds[0] < w
        and send_bounds[1] < h
    ):
        sx, sy, sw, sh = send_bounds
        scan_x0 = max(win_x + 310, sx - 130)
        scan_x1 = max(scan_x0 + 1, min(w, sx - 4))
        scan_y0 = max(0, sy - 4)
        scan_y1 = min(h, sy + sh + 4)
        if scan_x1 - scan_x0 >= 14 and scan_y1 - scan_y0 >= 14:
            bg_x0 = max(win_x + 310, scan_x0 - 140)
            bg_box = (
                (bg_x0, scan_y0, scan_x0, scan_y1)
                if (scan_x0 - bg_x0) >= 24
                else (scan_x0, scan_y0, scan_x1, min(scan_y1, scan_y0 + 4))
            )
            bg = _estimate_box_bg_rgb(raw, w, h, bg_box)
            clusters = _scan_horizontal_fg_clusters(
                raw,
                w,
                h,
                (scan_x0, scan_y0, scan_x1, scan_y1),
                bg,
                diff_thresh=8,
            )
            send_cy = sy + sh // 2
            valid_left = [
                c
                for c in clusters
                if 12 <= (c[2] - c[0] + 1) <= 96
                and 10 <= (c[3] - c[1] + 1) <= 48
                and c[4] >= 18
                and abs(((c[1] + c[3]) // 2) - send_cy) <= 14
            ]
            if valid_left:
                chosen = valid_left[-1]
                return ((chosen[0] + chosen[2]) // 2, (chosen[1] + chosen[3]) // 2)

    # Branch B: Send(S) not in AT-SPI2 -> locate paired `[🎙️]` + `[Send(S)]` clusters in bottom-right bar
    if (
        input_bounds is not None
        and input_bounds[2] >= 200
        and input_bounds[3] >= 24
        and input_bounds[0] < w
        and input_bounds[1] < h
    ):
        ix, iy, iw, ih = input_bounds
        below_space = win_bottom - (iy + ih)
        if below_space >= 28:
            bar_y0 = max(0, iy + ih - 4)
            bar_y1 = min(h, min(win_bottom - 4, iy + ih + 68))
        else:
            bar_y0 = max(0, max(iy + ih // 2, win_bottom - 60))
            bar_y1 = min(h, win_bottom - 4)
        bg_x0 = max(0, ix + 16)
        bg_x1 = max(bg_x0 + 40, min(w, ix + max(80, iw // 3)))
    else:
        bar_y0 = max(0, win_bottom - 64)
        bar_y1 = min(h, win_bottom - 6)
        bg_x0 = max(0, win_x + 340)
        bg_x1 = max(bg_x0 + 40, min(w, win_x + 560))

    scan_x0 = max(bg_x1, win_right - 280)
    scan_x1 = min(w, win_right - 8)
    if scan_x1 - scan_x0 < 80 or bar_y1 - bar_y0 < 16:
        return None

    bg = _estimate_box_bg_rgb(raw, w, h, (bg_x0, bar_y0, bg_x1, bar_y1))
    clusters = _scan_horizontal_fg_clusters(
        raw,
        w,
        h,
        (scan_x0, bar_y0, scan_x1, bar_y1),
        bg,
        diff_thresh=8,
        min_col_hits=3,
    )
    valid_btns = [
        c
        for c in clusters
        if 12 <= (c[2] - c[0] + 1) <= 140
        and 12 <= (c[3] - c[1] + 1) <= 52
        and c[4] >= 20
    ]
    if len(valid_btns) < 2:
        return None

    send_cand = valid_btns[-1]
    mic_cand = valid_btns[-2]
    send_w = send_cand[2] - send_cand[0] + 1
    mic_w = mic_cand[2] - mic_cand[0] + 1
    gap = send_cand[0] - mic_cand[2] - 1
    send_cy = (send_cand[1] + send_cand[3]) // 2
    mic_cy = (mic_cand[1] + mic_cand[3]) // 2
    if (
        40 <= send_w <= 140
        and 12 <= mic_w <= 96
        and 5 <= gap <= 48
        and abs(mic_cy - send_cy) <= 12
    ):
        return ((mic_cand[0] + mic_cand[2]) // 2, mic_cy)
    return None


def has_composer_recording_bar_changed_pillow(
    pre_png: bytes | None,
    post_png: bytes | None,
    anchor_point: tuple[int, int],
) -> bool:
    """Return True if the composer action bar visually morphed into an active click-to-record bar."""
    if not pre_png or not post_png or pre_png == post_png:
        return False
    try:
        with Image.open(io.BytesIO(pre_png)) as i1, Image.open(io.BytesIO(post_png)) as i2:
            if i1.size != i2.size or i1.size[0] < 640 or i1.size[1] < 480:
                return False
            w, h = i1.size
            ax, ay = anchor_point
            box = (
                max(0, ax - 110),
                max(0, ay - 24),
                min(w, ax + 110),
                min(h, ay + 24),
            )
            if box[2] - box[0] < 40 or box[3] - box[1] < 16:
                return False
            c1 = i1.convert("RGB").crop(box).tobytes()
            c2 = i2.convert("RGB").crop(box).tobytes()
    except Exception:
        return False

    total_px = len(c1) // 3
    if total_px <= 0:
        return False
    changed = 0
    for off in range(0, len(c1), 3):
        if (
            abs(c1[off] - c2[off]) >= 20
            or abs(c1[off + 1] - c2[off + 1]) >= 20
            or abs(c1[off + 2] - c2[off + 2]) >= 20
        ):
            changed += 1
    return (changed / total_px) >= 0.18


def find_voice_recording_bar_pillow(
    screen_png: bytes | None,
    *,
    input_bounds: tuple[int, int, int, int] | None = None,
    window_bounds: tuple[int, int, int, int] | None = None,
) -> dict[str, tuple[int, int]] | None:
    """Locate WeChat 4.1.13+ active/stale `[ (×)  [ N\" ((•  (↑) ] ]` recording bar controls.

    Distinguishes the circular WeChat-green `(↑)` send button (`~28x28px`) inside a wide recording pill
    from the rectangular `[Send(S)]` composer button, returning `{"send": (sx, sy), "cancel": (cx, cy)}`.
    """
    if not screen_png:
        return None
    try:
        with Image.open(io.BytesIO(screen_png)) as opened:
            img = opened.convert("RGB")
    except Exception:
        return None

    w, h = img.size
    if w < 320 or h < 120:
        return None
    raw = img.tobytes()

    if (
        window_bounds is not None
        and window_bounds[2] >= 640
        and window_bounds[3] >= 480
    ):
        win_x, win_y, win_w, win_h = window_bounds
    else:
        win_x, win_y, win_w, win_h = 0, 0, w, h
    win_right = min(w, win_x + win_w)
    win_bottom = min(h, win_y + win_h)

    if (
        input_bounds is not None
        and input_bounds[2] >= 200
        and input_bounds[3] >= 24
        and input_bounds[0] < w
        and input_bounds[1] < h
    ):
        ix, iy, _iw, ih = input_bounds
        below_space = win_bottom - (iy + ih)
        if below_space >= 28:
            bar_y0 = max(0, iy + ih - 8)
            bar_y1 = min(h, min(win_bottom - 2, iy + ih + 72))
        else:
            bar_y0 = max(0, max(iy + ih // 3, win_bottom - 72))
            bar_y1 = min(h, win_bottom - 2)
        min_bar_x = max(0, ix)
    else:
        bar_y0 = max(0, win_bottom - 76 if win_h >= 480 else int(h * 0.45))
        bar_y1 = min(h, win_bottom - 2)
        min_bar_x = max(0, win_x + 300 if win_w >= 640 else 0)

    green_scan_x0 = max(min_bar_x, win_right - 140)
    green_scan_x1 = min(w, win_right - 4)
    if green_scan_x1 - green_scan_x0 < 24 or bar_y1 - bar_y0 < 20:
        return None

    gx0, gy0, gx1, gy1 = w, h, -1, -1
    green_count = 0
    for y in range(bar_y0, bar_y1):
        row_off = y * w * 3
        for x in range(green_scan_x0, green_scan_x1):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if g >= 155 and r <= 95 and b <= 145 and (g - r) >= 90 and (g - b) >= 45:
                green_count += 1
                if x < gx0:
                    gx0 = x
                if x > gx1:
                    gx1 = x
                if y < gy0:
                    gy0 = y
                if y > gy1:
                    gy1 = y

    if green_count < 140 or gx1 < gx0 or gy1 < gy0:
        return None

    gw = gx1 - gx0 + 1
    gh = gy1 - gy0 + 1
    # Must be a round circle (~24..44px), NOT the wide rectangular Send(S) pill (~84x34px)
    if not (18 <= gw <= 48 and 18 <= gh <= 48 and abs(gw - gh) <= 12):
        return None

    send_cx = (gx0 + gx1) // 2
    send_cy = (gy0 + gy1) // 2

    # Estimate flat composer background to the left of the recording bar (or just above it on narrow crops)
    left_bg_x0 = max(min_bar_x, gx0 - 380)
    left_bg_x1 = max(left_bg_x0 + 1, gx0 - 250)
    if left_bg_x1 - left_bg_x0 >= 32:
        bg_box = (left_bg_x0, max(0, gy0 - 6), left_bg_x1, min(h, gy1 + 6))
    else:
        above_y0 = max(0, gy0 - 44)
        above_y1 = max(above_y0 + 1, gy0 - 12)
        bg_box = (max(0, gx0 - 220), above_y0, min(w, gx1), above_y1)
    bg_r, bg_g, bg_b = _estimate_box_bg_rgb(raw, w, h, bg_box)

    band_y0 = max(0, gy0 - 6)
    band_y1 = min(h, gy1 + 7)
    pill_scan_x0 = max(min_bar_x, gx0 - 310)
    pill_scan_x1 = min(w, gx1 + 10)
    active_cols: list[int] = []
    for x in range(pill_scan_x0, pill_scan_x1):
        hits = 0
        for y in range(band_y0, band_y1):
            idx = (y * w + x) * 3
            if (
                abs(raw[idx] - bg_r) >= 7
                or abs(raw[idx + 1] - bg_g) >= 7
                or abs(raw[idx + 2] - bg_b) >= 7
            ):
                hits += 1
        if hits >= 6:
            active_cols.append(x)

    if not active_cols:
        return None

    col_groups: list[tuple[int, int]] = []
    g_start = active_cols[0]
    g_prev = active_cols[0]
    for x in active_cols[1:]:
        if x - g_prev <= 3:
            g_prev = x
        else:
            col_groups.append((g_start, g_prev))
            g_start = x
            g_prev = x
    col_groups.append((g_start, g_prev))

    pill_grp: tuple[int, int] | None = None
    pill_idx = -1
    for idx_g, (cx0, cx1) in enumerate(col_groups):
        if cx0 <= gx0 - 55 and cx1 >= gx1 - 3 and 95 <= (cx1 - cx0 + 1) <= 360:
            pill_grp = (cx0, cx1)
            pill_idx = idx_g
            break

    if pill_grp is None:
        return None

    px0, _px1 = pill_grp
    cancel_cx: int | None = None
    if pill_idx > 0:
        prev_x0, prev_x1 = col_groups[pill_idx - 1]
        prev_w = prev_x1 - prev_x0 + 1
        gap = px0 - prev_x1 - 1
        if 14 <= prev_w <= 52 and 2 <= gap <= 36:
            cancel_cx = (prev_x0 + prev_x1) // 2

    if cancel_cx is None:
        # Fallback: scan for high-contrast `×` glyph immediately left of the recording pill
        glyph_xs: list[int] = []
        for x in range(max(min_bar_x, px0 - 56), max(min_bar_x, px0 - 6)):
            for y in range(max(0, send_cy - 10), min(h, send_cy + 11)):
                idx = (y * w + x) * 3
                if (
                    abs(raw[idx] - bg_r) >= 24
                    or abs(raw[idx + 1] - bg_g) >= 24
                    or abs(raw[idx + 2] - bg_b) >= 24
                ):
                    glyph_xs.append(x)
                    break
        if len(glyph_xs) >= 4:
            cancel_cx = (glyph_xs[0] + glyph_xs[-1]) // 2
        else:
            cancel_cx = max(min_bar_x + 12, px0 - 24)

    return {
        "send": (send_cx, send_cy),
        "cancel": (cancel_cx, send_cy),
    }


def find_context_menu_first_item_pillow(
    pre_png: bytes | None,
    post_png: bytes | None,
    anchor_point: tuple[int, int],
) -> tuple[int, int] | None:
    """Locate the first menu row (`Audio to Text` / `转文字`) of a newly opened QML popup menu near `anchor_point`."""
    if not pre_png or not post_png or pre_png == post_png:
        return None
    try:
        with Image.open(io.BytesIO(pre_png)) as i1, Image.open(io.BytesIO(post_png)) as i2:
            if i1.size != i2.size or i1.size[0] < 320 or i1.size[1] < 240:
                return None
            w, h = i1.size
            ax, ay = anchor_point
            bx0 = max(0, ax - 260)
            by0 = max(0, ay - 240)
            bx1 = min(w, ax + 260)
            by1 = min(h, ay + 260)
            bw = bx1 - bx0
            bh = by1 - by0
            if bw < 96 or bh < 72:
                return None
            c1 = i1.convert("RGB").crop((bx0, by0, bx1, by1)).tobytes()
            c2 = i2.convert("RGB").crop((bx0, by0, bx1, by1)).tobytes()
    except Exception:
        return None

    col_hits = [0] * bw
    row_hits = [0] * bh
    total_diff = 0
    for ry in range(bh):
        roff = ry * bw * 3
        rhits = 0
        for rx in range(bw):
            idx = roff + rx * 3
            if (
                abs(c1[idx] - c2[idx]) >= 2
                or abs(c1[idx + 1] - c2[idx + 1]) >= 2
                or abs(c1[idx + 2] - c2[idx + 2]) >= 2
            ):
                rhits += 1
                col_hits[rx] += 1
        row_hits[ry] = rhits
        total_diff += rhits

    # Menu popup card is ~120..260px wide and >= 72px tall
    if total_diff < 3500:
        return None

    active_cols = [rx for rx, cnt in enumerate(col_hits) if cnt >= 40]
    if not active_cols:
        return None
    best_cseg = (active_cols[0], active_cols[0])
    cs = active_cols[0]
    cp = active_cols[0]
    for rx in active_cols[1:]:
        if rx - cp <= 4:
            cp = rx
        else:
            if (cp - cs) > (best_cseg[1] - best_cseg[0]):
                best_cseg = (cs, cp)
            cs = rx
            cp = rx
    if (cp - cs) > (best_cseg[1] - best_cseg[0]):
        best_cseg = (cs, cp)

    mw = best_cseg[1] - best_cseg[0] + 1
    if not (90 <= mw <= 300):
        return None

    active_rows = [ry for ry, cnt in enumerate(row_hits) if cnt >= int(mw * 0.35)]
    if not active_rows:
        return None
    best_rseg = (active_rows[0], active_rows[0])
    rs = active_rows[0]
    rp = active_rows[0]
    for ry in active_rows[1:]:
        if ry - rp <= 4:
            rp = ry
        else:
            if (rp - rs) > (best_rseg[1] - best_rseg[0]):
                best_rseg = (rs, rp)
            rs = ry
            rp = ry
    if (rp - rs) > (best_rseg[1] - best_rseg[0]):
        best_rseg = (rs, rp)

    mh = best_rseg[1] - best_rseg[0] + 1
    if not (64 <= mh <= 420):
        return None

    menu_left = bx0 + best_cseg[0]
    menu_top = by0 + best_rseg[0]
    return (menu_left + mw // 2, menu_top + 22)


__all__ = [
    "find_chat_bubble_pillow",
    "find_context_menu_first_item_pillow",
    "find_login_window_pillow",
    "find_media_bubble_pillow",
    "find_orange_payment_bubble_pillow",
    "find_outgoing_bubble_pillow",
    "find_payment_modal_button_pillow",
    "find_voice_bubble_pillow",
    "find_voice_button_pillow",
    "find_voice_recording_bar_pillow",
    "find_voip_action_buttons_pillow",
    "has_composer_recording_bar_changed_pillow",
    "is_valid_login_card_crop",
    "match_template_pillow",
    "refine_bubble_point_in_rows_pillow",
]
