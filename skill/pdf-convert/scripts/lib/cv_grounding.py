"""Deterministic CV layout, ruled & borderless table-cell grid, and OCR grounding engine.

Combines:
  1. BGR/HSV watermark-resistant & chromatic-aware OpenCV ruled-table detection
     (fixed-stroke double-rule collapsing, rectangular Union-Find decomposition,
     decorative page-frame rejection, diagonal/arrow/chromatic overlay flags).
  2. Text-alignment X-gutter + horizontal-rule borderless/shaded table detector
     (handles financial statements and shaded tables with non-uniform columns).
  3. Hybrid digital-PDF + embedded-image RapidOCR merging, plus ink-projection
     line recovery fallback for heavily over-inked scans.
  4. Column-aware text clustering and clean marginalia detection.

Pure-Python ADE contract helpers (`bind_html_table_cells`, `bind_chunk_lines_and_snap`,
`build_landingai_v2_export`, `parse_normalized_box`, `write_scaffold_json`) live in
`lib.ade_grounding` and are re-exported here with zero top-level `cv2` dependency.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from .ade_grounding import (
    ONTOLOGY_ANY_RE,
    ONTOLOGY_PREFIX_RE,
    ONTOLOGY_SUFFIX_RE,
    REPEATED_CHAR_RUN_RE,
    bind_chunk_lines_and_snap,
    bind_html_table_cells,
    box_iou,
    box_list_to_dict,
    build_landingai_v2_export,
    is_corrupt_pdf_text_layer,
    iter_ontology_blocks,
    parse_normalized_box,
    parse_ontology_block,
    round_box,
    write_scaffold_json,
)

_OCR_SINGLETON: Any = None
_NUMERIC_TOKEN_RE = re.compile(r"^[(\[\-\+]?\d[\d.,/%]*[)\]]?$")


def _get_ocr():
    global _OCR_SINGLETON
    if _OCR_SINGLETON is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR_SINGLETON = RapidOCR()
    return _OCR_SINGLETON


def _round_box(box: list[float], digits: int = 5) -> list[float]:
    return round_box(box, digits)


def _cluster_1d(vals: list[int], tol: int) -> list[int]:
    if not vals:
        return []
    ordered = sorted(vals)
    groups: list[list[int]] = [[ordered[0]]]
    for value in ordered[1:]:
        if value - groups[-1][-1] <= tol:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [int(round(sum(g) / len(g))) for g in groups]


def _extract_native_pdf_lines(
    pdf_path: Path,
    page_index: int,
    pdf_doc: Any = None,
) -> tuple[list[dict[str, Any]], list[list[float]]]:
    """Return normalized native text lines AND large un-OCRed embedded image boxes."""
    import fitz

    owns_doc = pdf_doc is None
    doc = pdf_doc if pdf_doc is not None else fitz.open(pdf_path)
    try:
        if page_index < 0 or page_index >= doc.page_count:
            return [], []
        page = doc.load_page(page_index)
        width = float(page.rect.width) or 1.0
        height = float(page.rect.height) or 1.0
        data = page.get_text("dict")
        try:
            image_infos = page.get_image_info()
        except Exception:
            image_infos = []
    finally:
        if owns_doc:
            doc.close()

    lines: list[dict[str, Any]] = []
    total_chars = 0
    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            text = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
            if not text:
                continue
            total_chars += len(text)
            x0, y0, x1, y1 = line["bbox"]
            box = _round_box([x0 / width, y0 / height, x1 / width, y1 / height])
            if box[2] > box[0] and box[3] > box[1]:
                lines.append({"box": box, "text": text, "conf": 1.0})

    if total_chars < 30:
        return [], []
    # Full-Page Scan Image Guard (v4.2): never trust hidden OCR text overlaid on a full-page scan image.
    p_area = max(1.0, width * height)
    for info in image_infos:
        bb = info.get("bbox")
        if bb and len(bb) == 4:
            if max(0.0, bb[2] - bb[0]) * max(0.0, bb[3] - bb[1]) / p_area >= 0.70:
                return [], []
    # Reject corrupt glyph-mapped / TCVN3 embedded PDF text layers so Gemini Vision reads clean pixels.
    if any(is_corrupt_pdf_text_layer("\n".join(ln["text"] for ln in lines))):
        return [], []

    # C6 hybrid PDF check: find large embedded images (>= 15% page area) lacking native text.
    # For full-page/dominant scans overlaid with a tiny native watermark (e.g. 1 URL line),
    # require proportional native text coverage so RapidOCR is never bypassed.
    untexted_images: list[list[float]] = []
    large_untexted_boxes: list[list[float]] = []
    max_untexted_area = 0.0
    for info in image_infos:
        bb = info.get("bbox")
        if not bb or len(bb) != 4:
            continue
        ibox = _round_box([bb[0] / width, bb[1] / height, bb[2] / width, bb[3] / height])
        area = max(0.0, ibox[2] - ibox[0]) * max(0.0, ibox[3] - ibox[1])
        if area < 0.15:
            continue
        chars_inside = 0
        lines_inside = 0
        for ln in lines:
            lb = ln["box"]
            cx, cy = (lb[0] + lb[2]) / 2.0, (lb[1] + lb[3]) / 2.0
            if ibox[0] <= cx <= ibox[2] and ibox[1] <= cy <= ibox[3]:
                chars_inside += len(ln["text"])
                lines_inside += 1
        is_untexted = chars_inside < 30 or (
            area >= 0.50 and (lines_inside <= 3 or chars_inside < int(area * 200))
        )
        if is_untexted:
            untexted_images.append(ibox)
            if area > max_untexted_area:
                max_untexted_area = area
            if area >= 0.65:
                large_untexted_boxes.append(ibox)

    if max_untexted_area >= 0.65 and (len(lines) <= 3 or total_chars < 200):
        chars_outside_large_untexted = 0
        for ln in lines:
            lb = ln["box"]
            cx, cy = (lb[0] + lb[2]) / 2.0, (lb[1] + lb[3]) / 2.0
            if not any(
                ibox[0] <= cx <= ibox[2] and ibox[1] <= cy <= ibox[3]
                for ibox in large_untexted_boxes
            ):
                chars_outside_large_untexted += len(ln["text"])
        if chars_outside_large_untexted < 30:
            return [], []

    return lines, untexted_images


def _extract_ocr_lines(
    img: Any,
    *,
    region_box: list[float] | None = None,
) -> list[dict[str, Any]]:
    """Run RapidOCR on a full page or cropped normalized region_box."""
    import cv2

    height, width = img.shape[:2]
    if region_box is not None:
        rx0 = max(0, int(region_box[0] * width))
        ry0 = max(0, int(region_box[1] * height))
        rx1 = min(width, int(region_box[2] * width))
        ry1 = min(height, int(region_box[3] * height))
        if rx1 - rx0 < 24 or ry1 - ry0 < 24:
            return []
        crop = img[ry0:ry1, rx0:rx1]
        ox0, oy0 = rx0 / width, ry0 / height
        ox_span, oy_span = (rx1 - rx0) / width, (ry1 - ry0) / height
    else:
        crop = img
        ox0, oy0, ox_span, oy_span = 0.0, 0.0, 1.0, 1.0

    ch, cw = crop.shape[:2]
    scale = min(1.0, 1600.0 / max(cw, ch))
    if scale < 1.0:
        resized = cv2.resize(crop, (int(cw * scale), int(ch * scale)), interpolation=cv2.INTER_AREA)
    else:
        resized = crop
    sw = float(resized.shape[1]) or 1.0
    sh = float(resized.shape[0]) or 1.0
    result, _ = _get_ocr()(resized)
    lines: list[dict[str, Any]] = []
    for item in (result or []):
        pts, text, conf = item
        xs = [ox0 + (p[0] / sw) * ox_span for p in pts]
        ys = [oy0 + (p[1] / sh) * oy_span for p in pts]
        box = _round_box([min(xs), min(ys), max(xs), max(ys)])
        if box[2] > box[0] and box[3] > box[1]:
            lines.append({"box": box, "text": str(text).strip(), "conf": round(float(conf), 3)})
    return lines


def _extract_ink_projection_lines(
    dark_mask: Any,
    width: int,
    height: int,
    tables: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Fallback text-line box detector for heavily smudged/over-inked scans where OCR fails."""
    import cv2
    import numpy as np

    masked = dark_mask.copy()
    for table in tables:
        x0, y0, x1, y1 = table["box"]
        cv2.rectangle(
            masked,
            (max(0, int(x0 * width) - 4), max(0, int(y0 * height) - 4)),
            (min(width, int(x1 * width) + 4), min(height, int(y1 * height) + 4)),
            0,
            -1,
        )
    # Remove 1px scanner salt noise while preserving crisp 2px printed glyph strokes, then bridge words along lines.
    clean = cv2.morphologyEx(masked, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (2, 2)))
    h_bridge = cv2.morphologyEx(
        clean,
        cv2.MORPH_CLOSE,
        cv2.getStructuringElement(cv2.MORPH_RECT, (max(25, width // 28), 3)),
    )
    # Use horizontal projection to isolate crisp text bands even when lines touch lightly.
    row_sum = np.sum(h_bridge > 0, axis=1)
    active = row_sum > max(20, int(width * 0.025))
    bands: list[tuple[int, int]] = []
    in_band = False
    start_y = 0
    for y in range(height):
        if active[y] and not in_band:
            start_y = y
            in_band = True
        elif not active[y] and in_band:
            if y - start_y >= max(10, int(height * 0.004)):
                bands.append((start_y, y))
            in_band = False
    if in_band and height - start_y >= max(10, int(height * 0.004)):
        bands.append((start_y, height))

    lines: list[dict[str, Any]] = []
    for y0, y1 in bands:
        band_h = y1 - y0
        if band_h > height * 0.08:
            # Skip large illustration blocks — leave them for visual_blobs.
            continue
        strip = h_bridge[y0:y1, :]
        col_sum = np.sum(strip > 0, axis=0)
        xs = np.where(col_sum > 0)[0]
        if xs.size == 0:
            continue
        # Split widely separated segments on the same row (e.g. footer text + page number).
        gap_px = max(30, int(width * 0.04))
        seg_start = int(xs[0])
        prev_x = int(xs[0])
        segs: list[tuple[int, int]] = []
        for xv in xs[1:]:
            xi = int(xv)
            if xi - prev_x > gap_px:
                segs.append((seg_start, prev_x))
                seg_start = xi
            prev_x = xi
        segs.append((seg_start, prev_x))
        for x0, x1 in segs:
            if x1 - x0 < max(12, int(width * 0.01)):
                continue
            box = _round_box([x0 / width, y0 / height, x1 / width, y1 / height])
            if box[2] > box[0] and box[3] > box[1]:
                lines.append({"box": box, "text": "", "conf": 0.0})
    return lines


def _decompose_component_rectangles(members: list[tuple[int, int]]) -> list[tuple[int, int, int, int]]:
    """Decompose a Union-Find cell component into disjoint maximal rectangles (prevents L-shape overlap)."""
    rs = [m[0] for m in members]
    cs = [m[1] for m in members]
    r0, r1, c0, c1 = min(rs), max(rs), min(cs), max(cs)
    if len(members) == (r1 - r0 + 1) * (c1 - c0 + 1):
        return [(r0, r1, c0, c1)]

    # Split non-rectangular components into contiguous horizontal runs per row,
    # then merge adjacent rows sharing identical (col_start, col_end).
    by_row: dict[int, list[int]] = {}
    for r, c in members:
        by_row.setdefault(r, []).append(c)
    row_runs: list[tuple[int, int, int]] = []
    for r in sorted(by_row):
        cols = sorted(set(by_row[r]))
        run_c0 = cols[0]
        prev_c = cols[0]
        for c in cols[1:]:
            if c == prev_c + 1:
                prev_c = c
            else:
                row_runs.append((r, run_c0, prev_c))
                run_c0 = prev_c = c
        row_runs.append((r, run_c0, prev_c))

    rects: list[list[int]] = []
    for r, rc0, rc1 in row_runs:
        merged = False
        for rect in rects:
            if rect[1] == r - 1 and rect[2] == rc0 and rect[3] == rc1:
                rect[1] = r
                merged = True
                break
        if not merged:
            rects.append([r, r, rc0, rc1])
    return [(a, b, c, d) for a, b, c, d in rects]


def _detect_ruled_tables(
    bw_grid: Any,
    bw_all: Any,
    chrom_mask: Any,
    width: int,
    height: int,
) -> tuple[list[dict[str, Any]], Any]:
    """Detect ruled tables, reconstruct merged cells cleanly, and detect overlays."""
    import cv2
    import numpy as np

    # C6 fix: slightly finer kernels recover faint scan lines (e.g. tap1_p58 table 3)
    # without picking up individual characters.
    h_len = max(40, width // 22)
    v_len = max(40, height // 30)
    h_raw = cv2.morphologyEx(bw_grid, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (h_len, 1)))
    v_raw = cv2.morphologyEx(bw_grid, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_len)))
    h_dil = cv2.dilate(h_raw, cv2.getStructuringElement(cv2.MORPH_RECT, (15, 5)))
    v_dil = cv2.dilate(v_raw, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 15)))
    grid = cv2.bitwise_or(h_dil, v_dil)

    # Fixed stroke-scale tolerance for double-ruled borders and mild scan skew
    # (C3 fix: bounded in pixels, never proportional to table span so >=22-row tables never collapse).
    double_rule_tol = max(10, min(22, int(min(width, height) * 0.008)))

    n_labels, _, stats, _ = cv2.connectedComponentsWithStats(grid, connectivity=8)
    tables: list[dict[str, Any]] = []
    for idx in range(1, n_labels):
        tx, ty, tw, th, _ = [int(v) for v in stats[idx]]
        if tw < width * 0.22 or th < height * 0.07:
            continue
        sub_h = h_raw[ty:ty + th, tx:tx + tw]
        sub_v = v_raw[ty:ty + th, tx:tx + tw]
        if cv2.countNonZero(sub_h) < tw * 1.1 or cv2.countNonZero(sub_v) < th * 1.1:
            continue

        h_proj = np.sum(sub_h > 0, axis=1)
        v_proj = np.sum(sub_v > 0, axis=0)
        h_ys_raw = [int(y) for y in np.where(h_proj > tw * 0.12)[0]]
        v_xs_raw = [int(x) for x in np.where(v_proj > th * 0.12)[0]]
        ys = _cluster_1d(h_ys_raw, tol=double_rule_tol)
        xs_cand = _cluster_1d(v_xs_raw, tol=double_rule_tol)
        # Filter out floating interior vertical arrows (e.g. H.41/H.42 on tap1_p82)
        # that neither touch the top/bottom table border nor span >= 40-50% of table height.
        xs: list[int] = []
        for vx in xs_cand:
            strip_c = sub_v[:, max(0, vx - double_rule_tol):min(tw, vx + double_rule_tol + 1)]
            ys_act = np.where(np.any(strip_c > 0, axis=1))[0]
            if ys_act.size == 0:
                continue
            cov_v = ys_act.size / float(th)
            span_v = (int(ys_act[-1]) - int(ys_act[0])) / float(th)
            touches_top = int(ys_act[0]) <= max(double_rule_tol * 2, int(th * 0.10))
            touches_bot = int(ys_act[-1]) >= th - max(double_rule_tol * 2, int(th * 0.10))
            if touches_top or touches_bot or cov_v >= 0.35 or (cov_v >= 0.22 and span_v >= 0.50):
                xs.append(vx)

        # Close open outer frames (e.g., borderless-outside academic or Tử Vi charts)
        if not ys or ys[0] > max(double_rule_tol * 2, int(th * 0.06)):
            ys = [0] + ys
        if ys[-1] < th - max(double_rule_tol * 2, int(th * 0.06)):
            ys = ys + [th - 1]
        if not xs or xs[0] > max(double_rule_tol * 2, int(tw * 0.06)):
            xs = [0] + xs
        if xs[-1] < tw - max(double_rule_tol * 2, int(tw * 0.06)):
            xs = xs + [tw - 1]

        # Re-cluster once after edge closure using fixed stroke-scale tolerance (C3).
        ys = _cluster_1d(ys, tol=double_rule_tol)
        xs = _cluster_1d(xs, tol=double_rule_tol)
        n_rows, n_cols = len(ys) - 1, len(xs) - 1
        if n_rows < 1 or n_cols < 1:
            continue

        # H6 fix: reject decorative single-box page borders with no real grid structure.
        area_ratio = (tw * th) / float(width * height)
        if n_rows == 1 and n_cols == 1:
            continue
        if area_ratio > 0.90 and (n_rows * n_cols) <= 2:
            continue

        parent = {(r, c): (r, c) for r in range(n_rows) for c in range(n_cols)}

        def find(node: tuple[int, int]) -> tuple[int, int]:
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        def union(a: tuple[int, int], b: tuple[int, int]) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        band = max(6, min(14, int(min(tw, th) * 0.012)))
        for r in range(n_rows):
            y1, y2 = ys[r], ys[r + 1]
            span = max(1, y2 - y1)
            for c in range(n_cols - 1):
                wx = xs[c + 1]
                strip = sub_v[
                    y1 + int(span * 0.15):y2 - int(span * 0.15),
                    max(0, wx - band):min(tw, wx + band + 1),
                ]
                cov = float(np.mean(np.any(strip > 0, axis=1))) if strip.size else 0.0
                if cov < 0.35:
                    union((r, c), (r, c + 1))

        for r in range(n_rows - 1):
            wy = ys[r + 1]
            for c in range(n_cols):
                x1, x2 = xs[c], xs[c + 1]
                span = max(1, x2 - x1)
                strip = sub_h[
                    max(0, wy - band):min(th, wy + band + 1),
                    x1 + int(span * 0.15):x2 - int(span * 0.15),
                ]
                cov = float(np.mean(np.any(strip > 0, axis=0))) if strip.size else 0.0
                if cov < 0.35:
                    union((r, c), (r + 1, c))

        groups: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for rc in parent:
            groups.setdefault(find(rc), []).append(rc)

        cells = []
        for members in groups.values():
            for r0, r1, c0, c1 in _decompose_component_rectangles(members):
                cells.append({
                    "row": r0,
                    "col": c0,
                    "rowspan": r1 - r0 + 1,
                    "colspan": c1 - c0 + 1,
                    "box": _round_box([
                        (tx + xs[c0]) / width,
                        (ty + ys[r0]) / height,
                        (tx + xs[c1 + 1]) / width,
                        (ty + ys[r1 + 1]) / height,
                    ]),
                })
        cells.sort(key=lambda item: (item["row"], item["col"]))

        table_box = _round_box([
            (tx + xs[0]) / width,
            (ty + ys[0]) / height,
            (tx + xs[-1]) / width,
            (ty + ys[-1]) / height,
        ])
        bx0, by0, bx1, by1 = table_box
        bw_span = bx1 - bx0
        bh_span = by1 - by0
        box_area = bw_span * bh_span
        touches_outer_margin = (
            bx0 <= 0.035 or by0 <= 0.035 or bx1 >= 0.965 or by1 >= 0.965
        )
        if len(cells) <= 1:
            continue
        if (n_rows == 1 or n_cols == 1) and len(cells) <= 3 and (
            box_area >= 0.25
            or (bx0 <= 0.035 and bx1 >= 0.95)
            or (by0 <= 0.035 and by1 >= 0.95)
        ):
            continue
        if len(cells) <= 3 and bw_span >= 0.90 and bh_span >= 0.35 and touches_outer_margin:
            continue
        if len(cells) <= 4 and box_area >= 0.72 and (bx0 <= 0.035 or by0 <= 0.035):
            continue

        # Detect non-orthogonal lines/arrows, interior arrows crossing walls, AND colored overlays.
        # Mask out detected morphological grid strokes (handles slight scan skew without false hits).
        sub_grid = cv2.bitwise_or(h_dil[ty:ty + th, tx:tx + tw], v_dil[ty:ty + th, tx:tx + tw])
        no_grid = cv2.bitwise_and(bw_all[ty:ty + th, tx:tx + tw], cv2.bitwise_not(sub_grid))
        lines_p = cv2.HoughLinesP(
            no_grid, 1, np.pi / 180,
            threshold=100,
            minLineLength=max(40, int(min(tw, th) * 0.20)),
            maxLineGap=20,
        )
        diag_count = 0
        if lines_p is not None:
            for seg in lines_p[:, 0]:
                x1, y1, x2, y2 = [int(v) for v in seg]
                angle = abs(math.degrees(math.atan2(y2 - y1, x2 - x1)))
                if 10.0 <= angle <= 80.0 or 100.0 <= angle <= 170.0:
                    diag_count += 1

        # Detect orthogonal interior arrows crossing a cell divider while well away from grid lines
        # (e.g. vertical upward arrows in H.41/H.42 on tap1_p82).
        arrow_cross_count = 0
        x_margin = max(24, int(tw * 0.04))
        v_raw_cols = np.where(np.sum(sub_v > 0, axis=0) > th * 0.12)[0]
        interior_v_xs = _cluster_1d(
            [int(x) for x in v_raw_cols if all(abs(int(x) - gx) > x_margin for gx in xs)],
            tol=12,
        )
        edge_tol_y = max(double_rule_tol * 2, int(th * 0.10))
        for ax in interior_v_xs:
            col_strip = sub_v[:, max(0, ax - 6):min(tw, ax + 7)]
            ys_active = np.where(np.any(col_strip > 0, axis=1))[0]
            if ys_active.size:
                y_lo, y_hi = int(ys_active[0]), int(ys_active[-1])
                cov_a = ys_active.size / float(th)
                span_a = (y_hi - y_lo) / float(th)
                touches_edge = (y_lo <= edge_tol_y) or (y_hi >= th - edge_tol_y)
                crossed_rows = sum(1 for gy in ys[1:-1] if y_lo + 12 < gy < y_hi - 12)
                if not touches_edge and cov_a < 0.35 and span_a < 0.45 and 1 <= crossed_rows <= 2:
                    arrow_cross_count += 1

        # Also check chromatic (high-saturation colored) arrows/connectors inside the table (bacphai_p50).
        chrom_sub = cv2.bitwise_and(chrom_mask[ty:ty + th, tx:tx + tw], cv2.bitwise_not(sub_grid))
        chrom_lines = cv2.HoughLinesP(
            chrom_sub, 1, np.pi / 180,
            threshold=50,
            minLineLength=max(35, int(min(tw, th) * 0.14)),
            maxLineGap=22,
        )
        chrom_line_count = len(chrom_lines) if chrom_lines is not None else 0
        is_multi_cell_grid = n_rows >= 2 and n_cols >= 2 and len(cells) >= 6
        has_overlay = is_multi_cell_grid and (
            diag_count >= 2 or arrow_cross_count >= 1 or chrom_line_count >= 2
        )

        tables.append({
            "table_index": len(tables),
            "grid_type": "ruled",
            "box": table_box,
            "rows": n_rows,
            "cols": n_cols,
            "row_edges": [round((ty + y) / height, 5) for y in ys],
            "col_edges": [round((tx + x) / width, 5) for x in xs],
            "has_diagonal_overlay": has_overlay,
            "diagonal_count": diag_count,
            "arrow_cross_count": arrow_cross_count,
            "chromatic_overlay_count": chrom_line_count,
            "cells": cells,
        })

    tables.sort(key=lambda item: (item["box"][1], item["box"][0]))
    for idx, table in enumerate(tables):
        table["table_index"] = idx
    return tables, grid


def _find_column_edges_from_rows(
    rows: list[list[dict[str, Any]]],
    x_min: float,
    x_max: float,
) -> list[float]:
    """Infer non-uniform column edges from X-interval occupancy across multi-column rows."""
    multi_rows = [r for r in rows if len(r) >= 2]
    if len(multi_rows) < 2 or x_max <= x_min + 0.1:
        return []
    bins = 200
    span = x_max - x_min
    occ = [0] * bins
    for row in multi_rows:
        row_marks = [False] * bins
        for item in row:
            b = item["box"]
            # Trim 2 px equivalent at ends to expose tight gutters
            i0 = max(0, min(bins - 1, int(((b[0] - x_min) / span) * bins)))
            i1 = max(i0 + 1, min(bins, int(((b[2] - x_min) / span) * bins)))
            for k in range(i0, i1):
                row_marks[k] = True
        for k, flag in enumerate(row_marks):
            if flag:
                occ[k] += 1

    # Low-occupancy valleys (< 15% of multi-column rows) are candidate column gutters.
    low_thresh = max(1, int(len(multi_rows) * 0.14))
    gutters: list[float] = []
    in_gap = False
    g_start = 0
    for k in range(bins):
        is_low = occ[k] <= low_thresh
        if is_low and not in_gap:
            g_start = k
            in_gap = True
        elif not is_low and in_gap:
            # Ignore leading/trailing margin gaps
            if g_start > 2 and k < bins - 2 and (k - g_start) >= 2:
                mid = (g_start + k) / 2.0
                gutters.append(round(x_min + (mid / bins) * span, 5))
            in_gap = False

    if not gutters:
        return []
    edges = [round(x_min, 5), *gutters, round(x_max, 5)]
    # Drop ultra-narrow phantom slivers (< 2.5% page width)
    cleaned = [edges[0]]
    for e in edges[1:-1]:
        if e - cleaned[-1] >= 0.025 and (edges[-1] - e) >= 0.025:
            cleaned.append(e)
    cleaned.append(edges[-1])
    return cleaned if len(cleaned) >= 3 else []


def _find_image_column_edges(
    bw_visual: Any,
    width: int,
    height: int,
    x_min: float,
    x_max: float,
    multi_rows: list[dict[str, Any]],
) -> list[float]:
    """Find exact pixel-clean vertical whitespace gutters across multi-column rows only."""
    import cv2
    import numpy as np

    ix0 = max(0, int(x_min * width))
    ix1 = min(width, int(x_max * width))
    tw = ix1 - ix0
    if tw < 120 or len(multi_rows) < 2:
        return []
    strips = []
    for row in multi_rows:
        ry0 = max(0, int(row["y0"] * height))
        ry1 = min(height, int(row["y1"] * height))
        if ry1 > ry0 + 2:
            strips.append(bw_visual[ry0:ry1, ix0:ix1])
    if not strips:
        return []
    sub = np.vstack(strips)
    if sub.shape[0] < 40:
        return []
    h_rules = cv2.morphologyEx(sub, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, tw // 8), 1)))
    text_only = cv2.bitwise_and(sub, cv2.bitwise_not(cv2.dilate(h_rules, np.ones((5, 5), np.uint8))))
    col_ink = np.mean(text_only > 0, axis=0)
    low = col_ink < 0.012
    min_gw = max(6, int(tw * 0.008))
    gutters: list[float] = []
    in_g = False
    g_start = 0
    for k in range(len(low)):
        if low[k] and not in_g:
            g_start = k
            in_g = True
        elif not low[k] and in_g:
            if g_start > min_gw and k < len(low) - min_gw and (k - g_start) >= min_gw:
                gutters.append(round((ix0 + (g_start + k) / 2.0) / width, 5))
            in_g = False
    if not gutters:
        return []
    edges = [round(x_min, 5), *gutters, round(x_max, 5)]
    cleaned = [edges[0]]
    for e in edges[1:-1]:
        if e - cleaned[-1] >= 0.020 and (edges[-1] - e) >= 0.020:
            cleaned.append(e)
    cleaned.append(edges[-1])
    return cleaned if len(cleaned) >= 3 else []


def _detect_borderless_tables(
    lines: list[dict[str, Any]],
    ruled_tables: list[dict[str, Any]],
    bw_grid: Any,
    bw_visual: Any,
    width: int,
    height: int,
) -> list[dict[str, Any]]:
    """Detect borderless and shaded-row tables (e.g. financial statements) via X-gutter alignment."""
    import cv2
    import numpy as np

    non_table = [ln for ln in lines if not _inside_any_table(ln["box"], ruled_tables)]
    if len(non_table) < 6:
        return []

    non_table.sort(key=lambda ln: ((ln["box"][1] + ln["box"][3]) / 2.0, ln["box"][0]))
    heights = sorted(ln["box"][3] - ln["box"][1] for ln in non_table)
    med_h = heights[len(heights) // 2] if heights else 0.016

    # Group text lines into visual rows.
    raw_rows: list[list[dict[str, Any]]] = []
    for ln in non_table:
        b = ln["box"]
        cy = (b[1] + b[3]) / 2.0
        placed = False
        if raw_rows:
            prev = raw_rows[-1]
            p_y0 = min(item["box"][1] for item in prev)
            p_y1 = max(item["box"][3] for item in prev)
            p_cy = (p_y0 + p_y1) / 2.0
            overlap = min(b[3], p_y1) - max(b[1], p_y0)
            min_h = min(b[3] - b[1], p_y1 - p_y0)
            if abs(cy - p_cy) <= max(0.006, med_h * 0.55) or (min_h > 0 and overlap / min_h >= 0.45):
                prev.append(ln)
                placed = True
        if not placed:
            raw_rows.append([ln])

    # Sort items left-to-right within each row and merge closely adjacent word boxes (< 0.012 gap)
    # into logical cell spans.
    rows: list[dict[str, Any]] = []
    for group in raw_rows:
        group.sort(key=lambda ln: ln["box"][0])
        merged_items: list[dict[str, Any]] = []
        for ln in group:
            if merged_items and (ln["box"][0] - merged_items[-1]["box"][2]) < 0.012:
                prev = merged_items[-1]
                prev["box"] = _round_box([
                    min(prev["box"][0], ln["box"][0]),
                    min(prev["box"][1], ln["box"][1]),
                    max(prev["box"][2], ln["box"][2]),
                    max(prev["box"][3], ln["box"][3]),
                ])
                prev["text"] = f"{prev['text']} {ln['text']}".strip()
            else:
                merged_items.append({"box": list(ln["box"]), "text": ln.get("text", "")})
        y0 = min(it["box"][1] for it in merged_items)
        y1 = max(it["box"][3] for it in merged_items)
        x0 = min(it["box"][0] for it in merged_items)
        x1 = max(it["box"][2] for it in merged_items)
        rows.append({"items": merged_items, "y0": y0, "y1": y1, "x0": x0, "x1": x1})

    # Precompute strong horizontal rules for corroborating 2-col or shaded tables.
    h_raw = cv2.morphologyEx(bw_grid, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(80, width // 6), 1)))
    h_rule_ys = [
        y / float(height)
        for y in _cluster_1d([int(y) for y in np.where(np.sum(h_raw > 0, axis=1) > width * 0.35)[0]], tol=8)
    ]

    # Partition rows into contiguous vertical candidate bands containing multi-column rows.
    # Tighten max_row_gap to 1.6x median line height (~0.018) so top letterheads and
    # bottom signature blocks separated by blank bands never fuse into a financial table.
    max_row_gap = max(0.018, med_h * 1.6)
    bands: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for row in rows:
        if row["y0"] >= 0.92 or row["y1"] <= 0.05:
            if cur:
                bands.append(cur)
                cur = []
            continue
        if cur and (row["y0"] - cur[-1]["y1"]) > max_row_gap:
            bands.append(cur)
            cur = []
        cur.append(row)
    if cur:
        bands.append(cur)

    # Inside each band, locate contiguous sub-slices dominated by multi-column rows.
    # Allow at most 1 consecutive single-span row (section header / wrapped label) so
    # 2-line centered document titles never bridge a top letterhead into a table below.
    detected: list[dict[str, Any]] = []
    for band in bands:
        n = len(band)
        i = 0
        while i < n:
            if len(band[i]["items"]) < 2:
                i += 1
                continue
            start = i
            j = i + 1
            single_streak = 0
            last_multi = i
            while j < n:
                if len(band[j]["items"]) >= 2:
                    last_multi = j
                    single_streak = 0
                else:
                    single_streak += 1
                    if single_streak > 1:
                        break
                j += 1
            sub = band[start:last_multi + 1]
            i = last_multi + 1

            # Trim a small leading letterhead (e.g. logo + form code separated from the
            # main table by a wide centered title row).
            if len(sub) >= 6:
                for split_idx in range(1, min(5, len(sub) - 3)):
                    row_s = sub[split_idx]
                    if len(row_s["items"]) == 1:
                        it_box = row_s["items"][0]["box"]
                        # Centered title row sits inside the middle of the page
                        if it_box[0] > 0.22 and it_box[2] < 0.82:
                            sub = sub[split_idx + 1:]
                            break

            multi_rows = [r for r in sub if len(r["items"]) >= 2]
            if len(sub) < 3 or len(multi_rows) < 3:
                continue

            x_min = min(r["x0"] for r in sub)
            x_max = max(r["x1"] for r in sub)
            y_min = min(r["y0"] for r in sub)
            y_max = max(r["y1"] for r in sub)
            if (x_max - x_min) < 0.35 or (y_max - y_min) < 0.08:
                continue

            text_col_edges = _find_column_edges_from_rows([r["items"] for r in sub], x_min, x_max)
            img_col_edges = _find_image_column_edges(bw_visual, width, height, x_min, x_max, multi_rows)
            # Prefer pixel-exact image gutters whenever they reveal >= as many columns (immune to sloppy PDF OCR layers)
            if len(img_col_edges) >= len(text_col_edges) and len(img_col_edges) >= 3:
                col_edges = img_col_edges
            else:
                col_edges = text_col_edges
            n_cols = len(col_edges) - 1
            if n_cols < 2:
                continue

            # Guard against 2-column academic prose!
            # A 2-column region is accepted as a borderless table ONLY when corroborated by:
            # (a) >= 2 horizontal rules spanning the region, OR
            # (b) numeric/short tabular right column (not long prose paragraphs), OR
            # (c) >= 3 columns (already excluded from 2-col prose).
            if n_cols == 2:
                rules_in = [ry for ry in h_rule_ys if y_min - 0.02 <= ry <= y_max + 0.02]
                right_items = [r["items"][-1] for r in multi_rows]
                short_or_num = sum(
                    1 for it in right_items
                    if (it["box"][2] - it["box"][0]) < 0.22
                    or any(_NUMERIC_TOKEN_RE.match(tok) for tok in it["text"].split())
                )
                left_widths = [r["items"][0]["box"][2] - r["items"][0]["box"][0] for r in multi_rows]
                right_widths = [it["box"][2] - it["box"][0] for it in right_items]
                looks_like_2col_prose = (
                    sum(1 for w in left_widths if w > 0.30) >= len(multi_rows) * 0.6
                    and sum(1 for w in right_widths if w > 0.30) >= len(multi_rows) * 0.6
                )
                if looks_like_2col_prose or (len(rules_in) < 2 and short_or_num < len(multi_rows) * 0.6):
                    continue

            # Build clean row_edges and per-cell grid records.
            # Expand table outer box slightly (+0.004) to enclose borderless row margins.
            t_x0 = max(0.0, x_min - 0.004)
            t_y0 = max(0.0, y_min - 0.004)
            t_x1 = min(1.0, x_max + 0.004)
            t_y1 = min(1.0, y_max + 0.004)
            col_edges[0] = round(t_x0, 5)
            col_edges[-1] = round(t_x1, 5)

            n_rows = len(sub)
            row_edges = [round(t_y0, 5)]
            for idx_r in range(n_rows - 1):
                mid_y = (sub[idx_r]["y1"] + sub[idx_r + 1]["y0"]) / 2.0
                row_edges.append(round(max(row_edges[-1] + 0.001, mid_y), 5))
            row_edges.append(round(max(row_edges[-1] + 0.001, t_y1), 5))

            cells: list[dict[str, Any]] = []
            for r_i, row in enumerate(sub):
                # Detect full-width section banner row (1 item spanning multiple columns or left-only with empty right cols)
                if len(row["items"]) == 1 and (row["items"][0]["box"][2] - row["items"][0]["box"][0]) > (t_x1 - t_x0) * 0.45:
                    cells.append({
                        "row": r_i,
                        "col": 0,
                        "rowspan": 1,
                        "colspan": n_cols,
                        "box": _round_box([col_edges[0], row_edges[r_i], col_edges[-1], row_edges[r_i + 1]]),
                    })
                else:
                    for c_i in range(n_cols):
                        cells.append({
                            "row": r_i,
                            "col": c_i,
                            "rowspan": 1,
                            "colspan": 1,
                            "box": _round_box([col_edges[c_i], row_edges[r_i], col_edges[c_i + 1], row_edges[r_i + 1]]),
                        })

            detected.append({
                "table_index": len(ruled_tables) + len(detected),
                "grid_type": "borderless",
                "box": _round_box([t_x0, t_y0, t_x1, t_y1]),
                "rows": n_rows,
                "cols": n_cols,
                "row_edges": row_edges,
                "col_edges": col_edges,
                "has_diagonal_overlay": False,
                "diagonal_count": 0,
                "cells": cells,
            })

    return detected


def _detect_visual_blobs(
    bw_visual: Any,
    width: int,
    height: int,
    tables: list[dict[str, Any]],
    lines: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Identify dark or chromatic graphic/diagram/logo/seal regions outside tables and text lines."""
    import cv2

    masked = bw_visual.copy()
    for table in tables:
        x0, y0, x1, y1 = table["box"]
        cv2.rectangle(
            masked,
            (max(0, int(x0 * width) - 8), max(0, int(y0 * height) - 8)),
            (min(width, int(x1 * width) + 8), min(height, int(y1 * height) + 8)),
            0,
            -1,
        )
    for ln in lines:
        x0, y0, x1, y1 = ln["box"]
        cv2.rectangle(
            masked,
            (max(0, int(x0 * width) - 4), max(0, int(y0 * height) - 4)),
            (min(width, int(x1 * width) + 4), min(height, int(y1 * height) + 4)),
            0,
            -1,
        )
    cleaned = cv2.morphologyEx(masked, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)))
    dilated = cv2.dilate(cleaned, cv2.getStructuringElement(cv2.MORPH_RECT, (25, 25)))
    n_labels, _, stats, _ = cv2.connectedComponentsWithStats(dilated, connectivity=8)
    blobs: list[dict[str, Any]] = []
    for idx in range(1, n_labels):
        x, y, w, h, _ = [int(v) for v in stats[idx]]
        if w < width * 0.05 or h < height * 0.035:
            continue
        # Ignore thin scanner edge margins
        if x < width * 0.02 and w < width * 0.04:
            continue
        if x + w > width * 0.98 and w < width * 0.04:
            continue
        ink = cv2.countNonZero(cleaned[y:y + h, x:x + w])
        if ink < 400:
            continue
        # H6 fix: ignore hollow full-page decorative border frames.
        if w > width * 0.85 and h > height * 0.85 and (ink / float(max(1, w * h))) < 0.05:
            continue
        blobs.append({
            "box": _round_box([x / width, y / height, (x + w) / width, (y + h) / height]),
            "ink_pixels": int(ink),
        })
    blobs.sort(key=lambda item: (item["box"][1], item["box"][0]))
    return blobs


def _inside_any_table(box: list[float], tables: list[dict[str, Any]]) -> bool:
    cx = (box[0] + box[2]) / 2.0
    cy = (box[1] + box[3]) / 2.0
    for table in tables:
        tb = table["box"]
        if tb[0] - 0.005 <= cx <= tb[2] + 0.005 and tb[1] - 0.005 <= cy <= tb[3] + 0.005:
            return True
    return False


def _is_marginalia_line(box: list[float], text: str) -> bool:
    """Detect top/bottom running headers, book titles, and page numbers without swallowing body prose."""
    if box[3] <= 0.065 or box[1] >= 0.905:
        return True
    # Allow running footer/page-number band in [0.87, 0.905) ONLY for short isolated lines
    if box[1] >= 0.870 and (box[2] - box[0]) < 0.60 and len(text.strip()) <= 60:
        return True
    return False


def _sort_blocks_reading_order(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order blocks cleanly; handle 2-column pages (left column top-to-bottom, then right)."""
    if len(blocks) < 4:
        blocks.sort(key=lambda b: (b["box"][1], b["box"][0]))
        return blocks

    body = [b for b in blocks if b["type_hint"] != "marginalia"]
    left_col = [b for b in body if b["box"][2] <= 0.51 and (b["box"][2] - b["box"][0]) <= 0.48]
    right_col = [b for b in body if b["box"][0] >= 0.49 and (b["box"][2] - b["box"][0]) <= 0.48]
    if len(left_col) >= 2 and len(right_col) >= 2:
        # Check vertical overlap between left and right columns
        ly0, ly1 = min(b["box"][1] for b in left_col), max(b["box"][3] for b in left_col)
        ry0, ry1 = min(b["box"][1] for b in right_col), max(b["box"][3] for b in right_col)
        if min(ly1, ry1) - max(ly0, ry0) >= 0.15:
            top_headers = sorted([b for b in blocks if b["box"][3] <= min(ly0, ry0) + 0.01], key=lambda b: (b["box"][1], b["box"][0]))
            top_ids = {id(b) for b in top_headers}
            bottom_footers = sorted([b for b in blocks if id(b) not in top_ids and b["box"][1] >= max(ly1, ry1) - 0.01], key=lambda b: (b["box"][1], b["box"][0]))
            bot_ids = {id(b) for b in bottom_footers}
            mid = [b for b in blocks if id(b) not in top_ids and id(b) not in bot_ids]
            mid_left = sorted([b for b in mid if (b["box"][0] + b["box"][2]) / 2.0 < 0.50], key=lambda b: (b["box"][1], b["box"][0]))
            mid_right = sorted([b for b in mid if (b["box"][0] + b["box"][2]) / 2.0 >= 0.50], key=lambda b: (b["box"][1], b["box"][0]))
            return top_headers + mid_left + mid_right + bottom_footers

    blocks.sort(key=lambda b: (b["box"][1], b["box"][0]))
    return blocks


def _cluster_text_blocks(lines: list[dict[str, Any]], tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cluster non-table text lines into clean paragraph/heading/marginalia regions."""
    non_table = [ln for ln in lines if not _inside_any_table(ln["box"], tables)]
    if not non_table:
        return []
    non_table.sort(key=lambda ln: (ln["box"][1], ln["box"][0]))
    heights = sorted(ln["box"][3] - ln["box"][1] for ln in non_table)
    median_h = heights[len(heights) // 2] if heights else 0.02
    v_thresh = max(0.012, median_h * 0.78)

    blocks: list[dict[str, Any]] = []
    for ln in non_table:
        b = ln["box"]
        is_margin = _is_marginalia_line(b, ln.get("text", ""))
        placed = False
        for blk in reversed(blocks):
            rb = blk["box"]
            blk_margin = blk["is_margin"]
            if is_margin != blk_margin:
                continue
            same_row = abs(b[1] - rb[1]) < median_h * 0.65 and abs(b[3] - rb[3]) < median_h * 0.65
            if same_row:
                # H6 fix: tighten horizontal merge gap from 0.075 to 0.025 so 2-column
                # pages (gutter 0.03-0.05) never merge across columns.
                h_gap = b[0] - rb[2] if b[0] >= rb[2] else rb[0] - b[2]
                if h_gap > 0.025:
                    continue
                blk["lines"].append(ln)
                blk["box"] = _round_box([min(rb[0], b[0]), min(rb[1], b[1]), max(rb[2], b[2]), max(rb[3], b[3])])
                placed = True
                break
            v_gap = b[1] - rb[3]
            if -0.004 <= v_gap <= v_thresh:
                # Require horizontal overlap AND compatible column span
                x_overlap = min(rb[2], b[2]) - max(rb[0], b[0])
                if x_overlap <= 0.0:
                    continue
                # Split on clear first-line paragraph indent when previous line ended short
                prev = blk["lines"][-1]["box"]
                if not is_margin and (b[0] - rb[0]) > 0.045 and prev[2] < rb[2] - 0.12:
                    continue
                blk["lines"].append(ln)
                blk["box"] = _round_box([min(rb[0], b[0]), min(rb[1], b[1]), max(rb[2], b[2]), max(rb[3], b[3])])
                placed = True
                break
        if not placed:
            blocks.append({"box": list(b), "lines": [ln], "is_margin": is_margin})

    result: list[dict[str, Any]] = []
    for blk in blocks:
        rb = blk["box"]
        padded = _round_box([rb[0] - 0.003, rb[1] - 0.003, rb[2] + 0.003, rb[3] + 0.003])
        is_marginalia = blk["is_margin"] and len(blk["lines"]) <= 2
        hint = "marginalia" if is_marginalia else "text"
        result.append({
            "block_index": 0,
            "type_hint": hint,
            "box": padded,
            "line_count": len(blk["lines"]),
            "text_preview": " ".join(ln["text"] for ln in blk["lines"])[:120].strip(),
            "lines": blk["lines"],
        })
    result = _sort_blocks_reading_order(result)
    for idx, blk in enumerate(result):
        blk["block_index"] = idx
    return result


def analyze_page_image(
    png_path: str | Path,
    *,
    page_id: int = 0,
    pdf_path: str | Path | None = None,
    page_index: int | None = None,
    use_ocr: bool = True,
    pdf_doc: Any = None,
) -> dict[str, Any]:
    """Compute a deterministic CV layout & coordinate scaffold for one page PNG."""
    import cv2
    import numpy as np

    path = Path(png_path)
    bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError(f"cannot read PNG for CV grounding: {path}")
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    height, width = gray.shape[:2]
    sat = hsv[:, :, 1]
    val = hsv[:, :, 2]

    # Adaptive foreground ink mask (captures faint scan rules as well as dark text)
    bw_adapt = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 25, 15)
    # Background-adaptive cutoffs prevent aged grey/brown scanned paper from counting as foreground ink
    # while preserving exact white-paper thresholds (215 / 180 / 175).
    y0_bg, y1_bg = int(height * 0.08), max(int(height * 0.08) + 1, int(height * 0.92))
    x0_bg, x1_bg = int(width * 0.08), max(int(width * 0.08) + 1, int(width * 0.92))
    sub_bg = gray[y0_bg:y1_bg, x0_bg:x1_bg]
    non_margin_bg = sub_bg[sub_bg < 248]
    paper_bg = float(np.percentile(non_margin_bg if non_margin_bg.size > sub_bg.size * 0.25 else sub_bg, 75))
    grid_cutoff = min(215.0, max(70.0, paper_bg - 20.0))
    vis_cutoff = min(180.0, max(60.0, paper_bg - 32.0))
    dark_cutoff = min(175.0, max(55.0, paper_bg - 35.0))
    bw_dark_local = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 41, 18)

    # C6: Neutral-ink grid mask excludes high-saturation colored arrows (bacphai_p50)
    # and ultra-light watermarks/shading.
    bw_grid = np.where((sat < 60) & (gray < grid_cutoff), bw_adapt, 0).astype(np.uint8)
    # C6: High-saturation chromatic mask isolates colored arrows, stamps, and logos.
    chrom_mask = np.where((sat >= 60) & (val < 235), 255, 0).astype(np.uint8)
    # C6: Visual-blob ink mask keeps dark ink OR colored graphics, eliminating faint watermarks cleanly.
    bw_visual = np.where((bw_adapt > 0) & ((gray < vis_cutoff) | ((sat >= 55) & (val < 235))), 255, 0).astype(np.uint8)
    dark_mask = np.where(
        ((bw_dark_local > 0) | (gray < max(40.0, dark_cutoff - 25.0))) & (gray < dark_cutoff), 255, 0
    ).astype(np.uint8)

    ruled_tables, _ = _detect_ruled_tables(bw_grid, bw_adapt, chrom_mask, width, height)

    text_source = "none"
    lines: list[dict[str, Any]] = []
    untexted_images: list[list[float]] = []
    if (pdf_path is not None or pdf_doc is not None) and page_index is not None:
        try:
            lines, untexted_images = _extract_native_pdf_lines(
                Path(pdf_path) if pdf_path is not None else Path(),
                int(page_index),
                pdf_doc=pdf_doc,
            )
            if lines:
                text_source = "pdf_native"
        except Exception:
            lines, untexted_images = [], []

    # C6 hybrid digital+image PDFs: OCR large embedded images that have no native text layer.
    if lines and untexted_images and use_ocr:
        extra_lines: list[dict[str, Any]] = []
        for ibox in untexted_images:
            try:
                extra_lines.extend(_extract_ocr_lines(gray, region_box=ibox))
            except Exception:
                continue
        if extra_lines:
            lines.extend(extra_lines)
            text_source = "pdf_hybrid"

    if not lines and use_ocr:
        try:
            lines = _extract_ocr_lines(gray)
            text_source = "rapidocr"
        except Exception:
            lines = []

    # Pure OpenCV ink-projection line boxes (excludes chromatic stamps/diagrams) for vision-only scans & smudged pages.
    dark_ratio = float(np.mean(dark_mask > 0))
    if (not use_ocr and not lines and dark_ratio >= 0.004) or (len(lines) <= 3 and dark_ratio > 0.08):
        neutral_dark = np.where(chrom_mask == 0, dark_mask, 0).astype(np.uint8)
        proj_lines = _extract_ink_projection_lines(neutral_dark, width, height, ruled_tables)
        if len(proj_lines) > len(lines) and (not use_ocr or len(proj_lines) > len(lines) + 2):
            lines = proj_lines
            text_source = "ink_projection_fallback"

    borderless_tables = _detect_borderless_tables(lines, ruled_tables, bw_grid, bw_visual, width, height)
    tables = sorted(ruled_tables + borderless_tables, key=lambda item: (item["box"][1], item["box"][0]))
    for idx, table in enumerate(tables):
        table["table_index"] = idx

    blocks = _cluster_text_blocks(lines, tables)
    visual_blobs = _detect_visual_blobs(bw_visual, width, height, tables, lines)

    return {
        "version": 2,
        "page_id": int(page_id),
        "png_name": path.name,
        "width": int(width),
        "height": int(height),
        "text_source": text_source,
        "dark_ratio": round(dark_ratio, 5),
        "tables": tables,
        "blocks": blocks,
        "visual_blobs": visual_blobs,
        "lines": lines,
    }


def refine_table_edges_from_image(
    png_path: str | Path,
    table_box: list[float],
    n_rows: int,
    n_cols: int,
    row_weights: list[float] | None = None,
) -> tuple[list[float] | None, list[float] | None]:
    """Compute exact non-uniform (row_edges, col_edges) inside a borderless table box via ink valleys."""
    import cv2
    import numpy as np

    path = Path(png_path)
    if not path.is_file() or n_rows < 1 or n_cols < 1:
        return None, None
    bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if bgr is None:
        return None, None
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    h, w = gray.shape
    bw = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 25, 15)
    dark = np.where((bw > 0) & ((gray < 180) | ((hsv[:, :, 1] >= 55) & (hsv[:, :, 2] < 235))), 255, 0).astype(np.uint8)

    x0 = max(0, int(table_box[0] * w))
    y0 = max(0, int(table_box[1] * h))
    x1 = min(w, int(table_box[2] * w))
    y1 = min(h, int(table_box[3] * h))
    tw, th = x1 - x0, y1 - y0
    if tw < 80 or th < 40:
        return None, None
    sub = dark[y0:y1, x0:x1]
    h_rules = cv2.morphologyEx(sub, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, tw // 8), 1)))
    text_only = cv2.bitwise_and(sub, cv2.bitwise_not(cv2.dilate(h_rules, np.ones((5, 5), np.uint8))))

    # 1. Exact (n_cols - 1) vertical whitespace valleys
    col_rel: list[float] | None = None
    if n_cols > 1:
        col_proj = np.mean(text_only > 0, axis=0)
        L = len(col_proj)
        k = max(3, int(L * 0.004) | 1)
        sm = np.convolve(col_proj, np.ones(k) / k, mode="same")
        thresh = max(0.008, float(np.percentile(sm, 15)) * 1.5)
        low = sm <= thresh
        runs: list[tuple[float, float]] = []
        in_r = False
        start_i = 0
        margin = max(4, int(L * 0.015))
        for i in range(L):
            if low[i] and not in_r:
                start_i = i
                in_r = True
            elif not low[i] and in_r:
                if start_i >= margin and i <= L - margin:
                    mid = (start_i + i) / 2.0
                    score = (i - start_i) / (float(np.mean(sm[start_i:i])) + 0.002)
                    runs.append((score, mid))
                in_r = False
        min_sep = max(6, int(L * 0.025))
        runs.sort(reverse=True)
        chosen: list[float] = []
        for _, mid in runs:
            if all(abs(mid - c) >= min_sep for c in chosen):
                chosen.append(mid)
                if len(chosen) == n_cols - 1:
                    break
        if len(chosen) == n_cols - 1:
            chosen.sort()
            col_rel = [0.0, *[c / L for c in chosen], 1.0]

    # 2. Exact (n_rows - 1) horizontal valleys via monotonic weighted DP.
    # For >=3-column tables (e.g. financial statements where Col 0 wraps onto 2 lines),
    # project across Col 1..N first so wrapped Col 0 lines never confuse row boundaries.
    def _dp_rows(proj: Any) -> list[float] | None:
        L = len(proj)
        if n_rows <= 1 or L < 20:
            return None
        k = max(3, int(L * 0.004) | 1)
        sm = np.convolve(proj, np.ones(k) / k, mode="same")
        thresh = max(0.008, float(np.percentile(sm, 15)) * 1.5)
        low = sm <= thresh
        valleys: list[float] = []
        in_r = False
        start_i = 0
        margin = max(4, int(L * 0.015))
        for i in range(L):
            if low[i] and not in_r:
                start_i = i
                in_r = True
            elif not low[i] and in_r:
                if start_i >= margin and i <= L - margin:
                    valleys.append(((start_i + i) / 2.0) / L)
                in_r = False
        K = n_rows - 1
        if len(valleys) < K:
            return None
        weights = row_weights if (row_weights and len(row_weights) == n_rows) else [1.0] * n_rows
        total_w = sum(weights) or float(n_rows)
        targets: list[float] = []
        acc = 0.0
        for wt in weights[:-1]:
            acc += wt / total_w
            targets.append(acc)
        M = len(valleys)
        INF = 1e9
        dp = [[INF] * M for _ in range(K)]
        parent = [[-1] * M for _ in range(K)]
        for j in range(M):
            dp[0][j] = (valleys[j] - targets[0]) ** 2
        for i in range(1, K):
            best_prev = INF
            best_idx = -1
            for j in range(i, M):
                if dp[i - 1][j - 1] < best_prev:
                    best_prev = dp[i - 1][j - 1]
                    best_idx = j - 1
                if best_idx >= 0:
                    dp[i][j] = best_prev + (valleys[j] - targets[i]) ** 2
                    parent[i][j] = best_idx
        end_j = min(range(K - 1, M), key=lambda j: dp[K - 1][j])
        if dp[K - 1][end_j] >= INF / 2:
            return None
        picked = [0.0] * K
        cur = end_j
        for i in range(K - 1, -1, -1):
            picked[i] = valleys[cur]
            cur = parent[i][cur]
        return [0.0, *picked, 1.0]

    row_rel: list[float] | None = None
    if n_rows > 1:
        if col_rel is not None and n_cols >= 3:
            c1_px = max(1, int(col_rel[1] * tw))
            row_rel = _dp_rows(np.mean(text_only[:, c1_px:] > 0, axis=1))
        if row_rel is None:
            row_rel = _dp_rows(np.mean(text_only > 0, axis=1))

    col_edges = [round(table_box[0] + r * (table_box[2] - table_box[0]), 5) for r in col_rel] if col_rel else None
    row_edges = [round(table_box[1] + r * (table_box[3] - table_box[1]), 5) for r in row_rel] if row_rel else None
    return row_edges, col_edges


def format_scaffold_for_prompt(scaffold: dict[str, Any]) -> str:
    """Render a compact, token-efficient spatial scaffold for the VLM slice prompt."""
    pid = scaffold.get("page_id", 0)
    out = [f"### CV Spatial Scaffold for page_{pid}.md ({scaffold.get('png_name', '')})"]
    out.append(
        "Coordinates are exact pixel-normalized [left, top, right, bottom] in [0,1]. "
        "Use these boxes as spatial anchors; transcribe ALL text strictly from the PNG image (never copy OCR typos)."
    )
    tables = scaffold.get("tables", [])
    if tables:
        out.append("Detected Tables:")
        for t in tables:
            kind = t.get("grid_type", "ruled")
            flag = " [DIAGONAL_OVERLAY_DETECTED: emit BOTH HTML <table> AND <:: ... : figure ::> describing lines/arrows!]" if t.get("has_diagonal_overlay") else ""
            out.append(
                f"  - Table {t['table_index']} ({kind}): box={t['box']} grid={t['rows']}x{t['cols']} "
                f"cells={len(t['cells'])}{flag}"
            )
            merged = [c for c in t["cells"] if c["rowspan"] > 1 or c["colspan"] > 1]
            for mc in merged[:16]:
                out.append(
                    f"      merged cell: row={mc['row']} col={mc['col']} "
                    f"rowspan={mc['rowspan']} colspan={mc['colspan']} box={mc['box']}"
                )
    blocks = scaffold.get("blocks", [])
    include_text_hint = str(scaffold.get("text_source") or "") == "pdf_native"
    if blocks:
        out.append("Detected Text / Marginalia Regions (reading order):")
        for b in blocks[:40]:
            if include_text_hint:
                preview = REPEATED_CHAR_RUN_RE.sub("", str(b.get("text_preview", "")).replace("\n", " ")).strip()[:60]
                if preview:
                    out.append(
                        f"  - R{b['block_index']} ({b['type_hint']}, {b['line_count']}L): "
                        f"box={b['box']} | hint: \"{preview}\""
                    )
                    continue
            out.append(
                f"  - R{b['block_index']} ({b['type_hint']}, {b['line_count']}L): "
                f"box={b['box']}"
            )
    blobs = scaffold.get("visual_blobs", [])
    if blobs:
        out.append("Detected Non-Table Visual/Figure/Logo/Stamp Blobs:")
        for idx, blob in enumerate(blobs[:12]):
            out.append(
                f"  - Visual {idx}: box={blob['box']} "
                "(inspect PNG; emit <:: ... : figure/logo/attestation/scan_code ::> if graphic/stamp/signature)"
            )
    return "\n".join(out)


__all__ = [
    "ONTOLOGY_ANY_RE",
    "ONTOLOGY_PREFIX_RE",
    "ONTOLOGY_SUFFIX_RE",
    "analyze_page_image",
    "bind_chunk_lines_and_snap",
    "bind_html_table_cells",
    "box_iou",
    "box_list_to_dict",
    "build_landingai_v2_export",
    "format_scaffold_for_prompt",
    "iter_ontology_blocks",
    "parse_normalized_box",
    "parse_ontology_block",
    "refine_table_edges_from_image",
    "round_box",
    "write_scaffold_json",
]
