"""Pure-Pillow pixel/template fallbacks for WeChat UI controls (< 15 MiB, zero OpenCV/OCR)."""

from __future__ import annotations

import io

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


def find_outgoing_bubble_pillow(
    screen_png: bytes,
    *,
    outbound_offset: int = 0,
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating the N-th from bottom WeChat green (#95EC69) self-sent bubble."""
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    left = max(0, int(w * 0.48))
    right = min(w, int(w * 0.92))
    top = max(0, int(h * 0.11))
    bottom = min(h, int(h * 0.79))
    raw = img.tobytes()

    step = 3
    matching_rows: list[tuple[int, int, int]] = []
    for y in range(top, bottom, step):
        row_off = y * w * 3
        xs: list[int] = []
        for x in range(left, right, step):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            # Official WeChat 4.x outgoing green bubble (#95EC69 / #89D961)
            if g >= 185 and 80 <= r <= 180 and 65 <= b <= 145 and (g - b) >= 55 and (g - r) >= 40:
                xs.append(x)
        if len(xs) >= 8 and (xs[-1] - xs[0]) >= 30:
            matching_rows.append((y, xs[0], xs[-1]))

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
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating the N-th from bottom incoming white (#FFFFFF) or outgoing green bubble."""
    if is_outbound:
        return find_outgoing_bubble_pillow(screen_png, outbound_offset=side_offset)

    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    left = max(0, int(w * 0.29))
    right = min(w, int(w * 0.62))
    top = max(0, int(h * 0.11))
    bottom = min(h, int(h * 0.79))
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
) -> tuple[int, int] | None:
    """Pure-Pillow fallback locating incoming white (#FFFFFF) or outgoing green (#95EC69) message bubbles."""
    return find_voice_bubble_pillow(screen_png, is_outbound=is_outbound, side_offset=side_offset)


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


def find_voip_action_buttons_pillow(
    screen_png: bytes,
    *,
    bounds: tuple[int, int, int, int] | None = None,
) -> dict[str, tuple[int, int] | None]:
    """Pure-Pillow fallback locating circular green Accept (#07C160) & red Hangup/Reject (#FA5151) buttons."""
    img = Image.open(io.BytesIO(screen_png)).convert("RGB")
    w, h = img.size
    bx, by, bw, bh = bounds if (bounds and bounds[2] > 0 and bounds[3] > 0) else (0, 0, w, h)
    left = max(0, min(w - 1, bx + int(bw * 0.05)))
    right = max(left + 1, min(w, bx + int(bw * 0.95)))
    top = max(0, min(h - 1, by + int(bh * 0.42)))
    bottom = max(top + 1, min(h, by + int(bh * 0.98)))
    raw = img.tobytes()

    green_pts: list[tuple[int, int]] = []
    red_pts: list[tuple[int, int]] = []
    step = 3
    for y in range(top, bottom, step):
        row_off = y * w * 3
        for x in range(left, right, step):
            idx = row_off + x * 3
            r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
            if g >= 165 and r <= 65 and b <= 130 and (g - r) >= 110:
                green_pts.append((x, y))
            elif r >= 195 and g <= 105 and b <= 105 and (r - g) >= 105:
                red_pts.append((x, y))

    accept_center: tuple[int, int] | None = None
    hangup_center: tuple[int, int] | None = None
    if len(green_pts) >= 20:
        accept_center = (
            sum(p[0] for p in green_pts) // len(green_pts),
            sum(p[1] for p in green_pts) // len(green_pts),
        )
    if len(red_pts) >= 20:
        hangup_center = (
            sum(p[0] for p in red_pts) // len(red_pts),
            sum(p[1] for p in red_pts) // len(red_pts),
        )
    return {"accept": accept_center, "hangup": hangup_center}


__all__ = [
    "find_chat_bubble_pillow",
    "find_orange_payment_bubble_pillow",
    "find_outgoing_bubble_pillow",
    "find_payment_modal_button_pillow",
    "find_voice_bubble_pillow",
    "find_voip_action_buttons_pillow",
    "match_template_pillow",
]
