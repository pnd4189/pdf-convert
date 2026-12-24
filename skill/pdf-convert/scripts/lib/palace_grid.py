"""Find the real 4x4 grid of a twelve-palace chart (Zi Wei Dou Shu) on a page image.

A palace chart has a merged 2x2 centre, so its middle rules stop at the centre and generic table detection
often misses them or takes diagonal arrows and notebook lines for rules. This finder looks for exactly five
vertical and five horizontal rules that together form such a chart.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import cv2
import numpy as np

# Earthly branch of each outer cell by (row, col); the layout is the same in every chart.
BRANCH_AT = {
    (0, 0): "巳", (0, 1): "午", (0, 2): "未", (0, 3): "申",
    (1, 0): "辰", (1, 3): "酉", (2, 0): "卯", (2, 3): "戌",
    (3, 0): "寅", (3, 1): "丑", (3, 2): "子", (3, 3): "亥",
}


def is_palace_layout(n_rows: int, n_cols: int, cells: list[dict[str, Any]]) -> bool:
    """True for a 4x4 table whose centre is one merged 2x2 cell."""
    return n_rows == 4 and n_cols == 4 and any(
        (c["row"], c["col"], c["rowspan"], c["colspan"]) == (1, 1, 2, 2) for c in cells
    )


def _pick(outer: np.ndarray, inner: np.ndarray, ends: tuple[np.ndarray, np.ndarray], lo: float, hi: float) -> tuple[float, list[int]]:
    """Best five edges on one axis; `outer` scores the four long rules, `inner` the middle one, `ends` the frame corners."""
    n, size = len(outer), hi - lo
    first = [i for i in range(max(0, int(lo - .3 * size)), min(n, int(lo + .3 * size)))]
    last = [i for i in range(max(0, int(hi - .3 * size)), min(n, int(hi + .3 * size)))]
    top = lambda idx, gain, near: sorted(idx, key=lambda i: gain[i] - .5 * abs(i - near) / size, reverse=True)[:40]
    begin, finish = outer + .8 * ends[0], outer + .8 * ends[1]
    best = (-9.0, [])
    for a in top(first, begin, lo):
        for b in top(last, finish, hi):
            if b - a < .45 * size:
                continue
            step, score, edges = (b - a) / 4, begin[a] + finish[b] - .5 * (abs(a - lo) + abs(b - hi)) / size, [a]
            for k in (1, 2, 3):
                c, r = a + k * step, .28 * step
                idx = np.arange(max(0, int(c - r)), min(n, int(c + r) + 1))
                gain = (inner if k == 2 else outer)[idx] - .9 * np.abs(idx - c) / step
                j = int(np.argmax(gain))
                score += float(gain[j])
                edges.append(int(idx[j]))
            if score > best[0]:
                best = (score, edges + [b])
    return best


def find_palace_grid(gray: np.ndarray, box: list[float], *hints: list[float]) -> dict[str, Any] | None:
    """Locate the chart near `box` (normalized l,t,r,b); `hints` are other boxes that may frame it, such as its figure.

    Returns normalized `cols` and `rows` (five edges each) with a 0-1 `confidence`, or None.
    """
    H, W = gray.shape
    seeds = []
    for l, t, r, b in (box, *hints):
        seeds.append([l, t, r, b])
        wide = (b - t) * H * 1.5 / W  # a box far wider than a chart also holds the text beside it
        if (r - l) * W > 2.1 * (b - t) * H:
            seeds += [[r - wide, t, r, b], [l, t, l + wide, b], [(l + r - wide) / 2, t, (l + r + wide) / 2, b]]
        elif (b - t) * H > 2.1 * (r - l) * W:
            tall = (r - l) * W / H
            seeds += [[l, t, r, t + tall], [l, b - tall, r, b], [l, (t + b - tall) / 2, r, (t + b + tall) / 2]]
    found = [g for g in (_find_near(gray, s) for s in seeds) if g]
    return max(found, key=lambda g: g["confidence"] + .5 * g["weakest"], default=None)


def _find_near(gray: np.ndarray, box: list[float]) -> dict[str, Any] | None:
    H, W = gray.shape
    l, t, r, b = box
    mx, my = .25 * (r - l), .25 * (b - t)
    X0, Y0, X1, Y1 = (int(max(0, l - mx) * W), int(max(0, t - my) * H), int(min(1, r + mx) * W), int(min(1, b + my) * H))
    crop = gray[Y0:Y1, X0:X1]
    if min(crop.shape) < 40:
        return None
    f = 900 / max(crop.shape)
    crop = cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_LINEAR)
    h, w = crop.shape
    ink = cv2.adaptiveThreshold(crop, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 41, 9)
    bx = [(l * W - X0) * f, (r * W - X0) * f]
    by = [(t * H - Y0) * f, (b * H - Y0) * f]
    span_x, span_y = max(12, int(.07 * (bx[1] - bx[0]))), max(12, int(.07 * (by[1] - by[0])))
    box_k = lambda kw, kh: cv2.getStructuringElement(cv2.MORPH_RECT, (kw, kh))
    # Widen strokes across the rule first, so a slightly tilted or hand-drawn rule still gives long runs.
    vert = cv2.dilate(cv2.morphologyEx(cv2.dilate(ink, box_k(3, 1)), cv2.MORPH_OPEN, box_k(1, span_y)), box_k(5, 1)) > 0
    hori = cv2.dilate(cv2.morphologyEx(cv2.dilate(ink, box_k(1, 3)), cv2.MORPH_OPEN, box_k(span_x, 1)), box_k(1, 5)) > 0

    def profiles(lines: np.ndarray, lo: float, hi: float) -> tuple[np.ndarray, np.ndarray]:
        q = (hi - lo) / 4
        part = lambda a, b: lines[max(0, int(a)):max(1, int(b))].mean(0)
        return part(lo, hi), (part(lo, lo + q) + part(hi - q, hi)) / 2

    def corners(lines: np.ndarray, edges: list[float]) -> tuple[np.ndarray, np.ndarray]:
        """Where the crossing rules start and stop: +1 at a clean start, resp. a clean end."""
        cov = np.mean([lines[:, min(lines.shape[1] - 1, max(0, int(e)))] for e in edges], axis=0).astype(float)
        d, pad = 12, np.pad(cov, 12)
        run = np.convolve(pad, np.ones(d) / d, "valid")
        after, before = run[d:d + len(cov)], run[:len(cov)]
        return after - before, before - after

    zero = lambda n: (np.zeros(n), np.zeros(n))
    xs, ys = [bx[0], 0, 0, 0, bx[1]], [by[0], 0, 0, 0, by[1]]
    sx = sy = -9.0
    ends_x = zero(w)
    for _ in range(3):
        sx, xs = _pick(*profiles(vert, ys[0], ys[4]), ends_x, *bx)
        if not xs:
            return None
        sy, ys = _pick(*profiles(hori.T, xs[0], xs[4]), corners(vert, [xs[0], xs[1], xs[3], xs[4]]), *by)
        if not ys:
            return None
        ends_x = corners(hori.T, [ys[0], ys[1], ys[3], ys[4]])
    vf, vi = profiles(vert, ys[0], ys[4])
    hf, hi_ = profiles(hori.T, xs[0], xs[4])
    seen = [vf[xs[0]], vf[xs[1]], vi[xs[2]], vf[xs[3]], vf[xs[4]], hf[ys[0]], hf[ys[1]], hi_[ys[2]], hf[ys[3]], hf[ys[4]]]
    norm = lambda v, off, full: round(min(1.0, max(0.0, (v / f + off) / full)), 5)
    return {"cols": [norm(x, X0, W) for x in xs], "rows": [norm(y, Y0, H) for y in ys],
            "confidence": round(float(np.mean(seen)), 3), "weakest": round(float(min(seen)), 3)}


def palace_grid_from_png(png_path: str | Path, box: list[float], *hints: list[float]) -> dict[str, Any] | None:
    if not Path(png_path).is_file():
        return None
    gray = cv2.imdecode(np.fromfile(str(png_path), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    return None if gray is None else find_palace_grid(gray, box, *hints)
