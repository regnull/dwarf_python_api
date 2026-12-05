"""Find open sky in a sweep of wide-camera photos (numpy + Pillow only).

Each photo becomes a coarse sky mask: smooth (low texture once stars are
median-filtered away), brighter than the foreground, and connected to the top
of the frame. Sky sits above whatever blocks it, so a smooth wall below a
tree line doesn't count. The masks are laid onto one azimuth x elevation grid
(1 degree cells) from each shot's yaw/pitch and the wide camera's field of
view, and the largest all-sky rectangle on that grid is the "open patch".

`measure_shift` (phase correlation) is used to learn how far and which way a
timed rotation actually turned the head, from two photos.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

WORK_W = 320          # analysis width in pixels


def _load(path: str | Path, width: int = WORK_W) -> Image.Image:
    img = Image.open(path).convert("RGB")
    h = round(img.height * width / img.width)
    return img.resize((width, h), Image.BILINEAR)


def _otsu(values: np.ndarray) -> float:
    hist, edges = np.histogram(values, bins=64, range=(0, 255))
    total = hist.sum()
    if total == 0:
        return 128.0
    centers = (edges[:-1] + edges[1:]) / 2
    w0 = np.cumsum(hist)
    w1 = total - w0
    m0 = np.cumsum(hist * centers)
    mu0 = m0 / np.maximum(w0, 1)
    mu1 = (m0[-1] - m0) / np.maximum(w1, 1)
    between = w0 * w1 * (mu0 - mu1) ** 2
    return float(centers[int(np.argmax(between))])


def sky_mask(path: str | Path, cell: int = 8, day: bool | None = None) -> dict:
    """Return {'mask': bool[rows, cols] (True = sky), 'day', 'brightness', ...}."""
    rgb = _load(path)
    gray_img = rgb.convert("L")
    smooth = gray_img.filter(ImageFilter.MedianFilter(5))          # removes stars, keeps edges
    g = np.asarray(smooth, dtype=np.float32)
    raw = np.asarray(gray_img, dtype=np.float32)
    col = np.asarray(rgb, dtype=np.float32)

    gy, gx = np.gradient(g)
    grad = np.hypot(gx, gy)
    mean = float(g.mean())
    is_day = (mean > 70) if day is None else day

    rows, cols = g.shape[0] // cell, g.shape[1] // cell
    g, raw, grad, col = (a[: rows * cell, : cols * cell] for a in (g, raw, grad, col))

    def cells(a):
        return a.reshape(rows, cell, cols, cell, *a.shape[2:]).swapaxes(1, 2)

    bright = cells(g).mean(axis=(2, 3))
    texture = np.median(cells(grad).reshape(rows, cols, -1), axis=2)
    # stars: pixels well above the star-free background
    stars = (cells(raw - g) > 25).sum(axis=(2, 3))

    thr = _otsu(bright.ravel())
    spread = float(bright.max() - bright.min())
    if is_day:
        blue = cells(col[..., 2] - col[..., 0]).mean(axis=(2, 3))
        candidate = (texture < 3.0) & ((bright > thr) | (blue > 15))
    else:
        bright_ok = bright > thr if spread > 12 else np.ones_like(bright, bool)
        candidate = (texture < 2.0) & (bright_ok | (stars > 0))

    # keep only sky connected to the top edge (4-connected flood fill)
    mask = np.zeros_like(candidate)
    stack = [(0, c) for c in range(cols) if candidate[0, c]]
    while stack:
        r, c = stack.pop()
        if mask[r, c]:
            continue
        mask[r, c] = True
        for dr, dc in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            rr, cc = r + dr, c + dc
            if 0 <= rr < rows and 0 <= cc < cols and candidate[rr, cc] and not mask[rr, cc]:
                stack.append((rr, cc))
    return {"mask": mask, "day": bool(is_day), "brightness": round(mean, 1),
            "sky_fraction": round(float(mask.mean()), 3), "size": rgb.size, "cell": cell}


def build_grid(shots: list[dict], hfov: float, vfov: float, flip_x: bool = False,
               flip_y: bool = False) -> dict:
    """shots: [{'path', 'yaw', 'pitch', 'mask'}] -> 1-degree grid of sky (True), ground/unknown (False).

    yaw is relative to where the sweep started, in the direction `turn` calls
    positive; elevation = pitch - 90.
    """
    yaws = [s["yaw"] for s in shots]
    els = [s["pitch"] - 90 for s in shots]
    az0 = math.floor(min(yaws) - hfov / 2)
    az1 = math.ceil(max(yaws) + hfov / 2)
    el0 = math.floor(min(els) - vfov / 2)
    el1 = math.ceil(max(els) + vfov / 2)
    W, H = az1 - az0, el1 - el0
    grid = np.zeros((H, W), bool)
    known = np.zeros((H, W), bool)
    for r in range(H):
        el = el1 - r - 0.5
        for c in range(W):
            az = az0 + c + 0.5
            best = None
            for s in shots:
                dx = az - s["yaw"]
                dy = el - (s["pitch"] - 90)
                if abs(dx) <= hfov / 2 and abs(dy) <= vfov / 2:
                    d = abs(dx)
                    if best is None or d < best[0]:
                        best = (d, s, dx, dy)
            if not best:
                continue
            _, s, dx, dy = best
            m = s["mask"]
            fx = dx / hfov + 0.5
            fy = 0.5 - dy / vfov
            if flip_x:
                fx = 1 - fx
            if flip_y:
                fy = 1 - fy
            mr = min(m.shape[0] - 1, max(0, int(fy * m.shape[0])))
            mc = min(m.shape[1] - 1, max(0, int(fx * m.shape[1])))
            grid[r, c] = m[mr, mc]
            known[r, c] = True
    return {"grid": grid, "known": known, "az0": az0, "el_top": el1}


def largest_rectangle(grid: np.ndarray) -> tuple[int, int, int, int] | None:
    """(row0, col0, row1, col1) inclusive of the largest all-True rectangle."""
    H, W = grid.shape
    heights = [0] * W
    best = (0, None)
    for r in range(H):
        for c in range(W):
            heights[c] = heights[c] + 1 if grid[r, c] else 0
        stack: list[int] = []
        for c in range(W + 1):
            h = heights[c] if c < W else 0
            while stack and heights[stack[-1]] >= h:
                top = stack.pop()
                height = heights[top]
                left = stack[-1] + 1 if stack else 0
                area = height * (c - left)
                if area > best[0]:
                    best = (area, (r - height + 1, left, r, c - 1))
            stack.append(c)
    return best[1]


def choose_target(shots, hfov, vfov, flip_x=False, flip_y=False, min_deg=6) -> dict:
    g = build_grid(shots, hfov, vfov, flip_x, flip_y)
    rect = largest_rectangle(g["grid"])
    out = {"sky_fraction": round(float(g["grid"].sum() / max(1, g["known"].sum())), 3)}
    if not rect:
        return {**out, "found": False}
    r0, c0, r1, c1 = rect
    w, h = c1 - c0 + 1, r1 - r0 + 1
    out.update(found=w >= min_deg and h >= min_deg, patch_deg=[w, h],
               yaw=round(g["az0"] + (c0 + c1 + 1) / 2, 1),
               elevation=round(g["el_top"] - (r0 + r1 + 1) / 2, 1),
               patch_yaw_range=[g["az0"] + c0, g["az0"] + c1 + 1],
               patch_elevation_range=[g["el_top"] - r1 - 1, g["el_top"] - r0])
    out["pitch"] = round(out["elevation"] + 90, 1)
    out["_grid"] = g
    out["_rect"] = rect
    return out


def render(shots, target: dict, out_path: Path, hfov: float, flip_x=False, flip_y=False,
           thumb_w: int = 240) -> Path:
    """Strip of the sweep: non-sky tinted red, chosen patch outlined green, yaw labels."""
    tiles = []
    for s in shots:
        im = _load(s["path"], thumb_w)
        m = s["mask"]
        overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        ch, cw = im.height / m.shape[0], im.width / m.shape[1]
        for r in range(m.shape[0]):
            for c in range(m.shape[1]):
                if not m[r, c]:
                    d.rectangle([c * cw, r * ch, (c + 1) * cw, (r + 1) * ch], fill=(255, 0, 0, 70))
        im = Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB")
        if target.get("found"):
            vfov = hfov * im.height / im.width
            (y0, y1), (e0, e1) = target["patch_yaw_range"], target["patch_elevation_range"]
            el_c = s["pitch"] - 90
            fx = [((y - s["yaw"]) / hfov + 0.5) for y in (y0, y1)]
            fy = [(0.5 - (e - el_c) / vfov) for e in (e1, e0)]
            if flip_x:
                fx = [1 - v for v in fx[::-1]]
            if flip_y:
                fy = [1 - v for v in fy[::-1]]
            if fx[1] > 0 and fx[0] < 1:
                ImageDraw.Draw(im).rectangle(
                    [max(0, fx[0]) * im.width, max(0, fy[0]) * im.height,
                     min(1, fx[1]) * im.width - 1, min(1, fy[1]) * im.height - 1],
                    outline=(0, 255, 0), width=3)
        ImageDraw.Draw(im).text((4, 4), f"yaw {s['yaw']:+.0f}  pitch {s['pitch']:.0f}", fill=(255, 255, 0))
        tiles.append(im)
    strip = Image.new("RGB", (sum(t.width for t in tiles) + 2 * (len(tiles) - 1), tiles[0].height), (40, 40, 40))
    x = 0
    for t in tiles:
        strip.paste(t, (x, 0))
        x += t.width + 2
    strip.save(out_path, quality=88)
    return out_path


def _ncc(a: np.ndarray, b: np.ndarray, dx: int, dy: int, min_overlap: float = 0.3) -> float:
    H, W = a.shape
    ax0, ax1 = max(0, -dx), min(W, W - dx)
    ay0, ay1 = max(0, -dy), min(H, H - dy)
    if ax1 - ax0 < W * min_overlap or ay1 - ay0 < H * min_overlap:
        return -2.0
    pa = a[ay0:ay1, ax0:ax1]
    pb = b[ay0 + dy:ay1 + dy, ax0 + dx:ax1 + dx]
    pa = pa - pa.mean()
    pb = pb - pb.mean()
    d = math.sqrt(float((pa * pa).sum() * (pb * pb).sum()))
    return float((pa * pb).sum() / d) if d else -2.0


def measure_shift(path_a: str | Path, path_b: str | Path, width: int = 640) -> tuple[float, float, float]:
    """How far the scene moved from A to B: (dx right, dy down) in pixels at `width`, and the match (NCC, 0-1).

    Brute-force normalized cross-correlation at 160 px (shifts up to 60% of the
    frame), refined at 320 px. Phase correlation was tried first and misjudged
    shifts this large.
    """
    def load(p, w):
        return np.asarray(_load(p, w).convert("L"), dtype=np.float32)
    a, b = load(path_a, 160), load(path_b, 160)
    H, W = a.shape
    best = (-2.0, 0, 0)
    for dy in range(-int(H * 0.4), int(H * 0.4) + 1):
        for dx in range(-int(W * 0.6), int(W * 0.6) + 1):
            v = _ncc(a, b, dx, dy)
            if v > best[0]:
                best = (v, dx, dy)
    a2, b2 = load(path_a, 320), load(path_b, 320)
    _, cx, cy = best
    fine = max(((_ncc(a2, b2, 2 * cx + i, 2 * cy + j), 2 * cx + i, 2 * cy + j)
                for i in range(-3, 4) for j in range(-3, 4)), key=lambda t: t[0])
    score, fx, fy = fine
    # a[y, x] matches b[y + fy, x + fx]: the scene moved right by fx, down by fy
    return fx * width / 320, fy * width / 320, round(score, 3)
