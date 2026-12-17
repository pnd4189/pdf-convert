"""Surgical page-level audit and salvage rehydration for `/pdf-convert --repair`.

Inspects an existing ADE JSON (LandingAI Gen2 `structure`, Gen1 0-based or 1-based
`split_level`, or multi-part `[phần 1-M].json` series) against its source PDF so
healthy pages are salvaged with 0 LLM tokens and ONLY defective/missing pages are
queued for `heavy_vision` re-OCR and spliced back into a 100%-complete Gen2 output.
"""

from __future__ import annotations

import json
import re
from statistics import median
import unicodedata
from pathlib import Path
from typing import Any

from .ade_grounding import (
    LEADER_PUNCT_RE,
    REPEATED_CHAR_RUN_RE,
    THOUGHT_LEAK_RE,
    WATERMARK_BANNER_RE,
    WATERMARK_URL_LINE_RE,
    _norm_tokens,
    extract_visible_body_chars,
    has_leaked_vision_source,
    is_corrupt_pdf_text_layer,
    iter_ontology_blocks,
    parse_normalized_box,
    round_box,
)

_PART_STEM_RE = re.compile(r"^(.*?)\s*\[phần\s+(\d+)-(\d+)\]$", re.IGNORECASE)
_VISION_SOURCE_RE = re.compile(
    r"<!--\s*VISION_SOURCE\s*:\s*.*?-->\s*",
    re.IGNORECASE | re.DOTALL,
)
_LEGACY_DIGIT_PNG_VS_RE = re.compile(
    r"<!--\s*VISION_SOURCE\s*:[^>\n]*/0*(\d+)\.png\b",
    re.IGNORECASE,
)
_STRICT_VN_DIACRITIC_RE = re.compile(
    r"[àáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ]"
)
_ALNUM_WORD_RE = re.compile(r"\b\w{2,}\b", re.UNICODE)
_QA_WARNING_RE = re.compile(r"<!--\s*QA_WARNING\s*:.*?-->\s*", re.IGNORECASE | re.DOTALL)
_BLANK_PAGE_RE = re.compile(r"<!--\s*TRANG TRỐNG\s*-\s*ĐÃ XÁC MINH\s*-->")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_MD_TABLE_RE = re.compile(r"\|[\s-]*-{3,}[\s-]*\|")
_TABLE_HTML_RE = re.compile(r"<table(?=[\s/>])[^>]*>", re.IGNORECASE)
_TABLE_ID_RE = re.compile(r"<table(?=[\s/>])[^>]*\s+id\s*=\s*['\"][^'\"]+['\"][^>]*>", re.IGNORECASE)
_TD_TAG_RE = re.compile(r"<t[dh](?=[\s/>])[^>]*>", re.IGNORECASE)
_TD_WITH_ID_RE = re.compile(r"<t[dh](?=[\s/>])[^>]*\s+id\s*=\s*['\"][^'\"]+['\"][^>]*>", re.IGNORECASE)
_ANCHOR_RE = re.compile(
    r"""<a\s+id\s*=\s*['"]([^'"]+)['"]\s*(?:box\s*=\s*['"]([^'"]+)['"])?\s*(?:>\s*</?a\s*/?>|/>)""",
    re.IGNORECASE,
)
_ID_ATTR_RE = re.compile(r"""(\s+id\s*=\s*)(['"])[^'"]*\2""", re.IGNORECASE)
_GEN2_FIGURE_RE = re.compile(
    r"""^\s*<figure(?:\s+type\s*=\s*['"]([^'"]+)['"])?\s*>\s*(?:<description>)?([\s\S]*?)(?:</description>)?\s*</figure>\s*$""",
    re.IGNORECASE,
)
_TABLE_BLOCK_RE = re.compile(
    r"""(<a\s+id\s*=\s*['"][^'"]+['"][^>]*>\s*</?a\s*/?>\s*)?(<table\b[\s\S]*?</table>)""",
    re.IGNORECASE,
)
_TABLE_TAG_ID_VAL_RE = re.compile(
    r"""<table(?=[\s/>])[^>]*\s+id\s*=\s*['"]([^'"]+)['"]""",
    re.IGNORECASE,
)


def resolve_existing_json_inputs(paths: list[Path]) -> tuple[list[Path], Path]:
    """Resolve existing JSON path(s), auto-discovering sibling `[phần k-M].json` parts."""
    if not paths:
        raise ValueError("at least one --existing-json path is required")
    resolved = [Path(p).expanduser().resolve(strict=True) for p in paths]
    for p in resolved:
        if not p.is_file() or p.suffix.lower() != ".json":
            raise ValueError(f"existing JSON is not a .json file: {p}")

    if len(resolved) == 1:
        m = _PART_STEM_RE.match(resolved[0].stem)
        if m:
            base = m.group(1).strip()
            total_m = int(m.group(3))
            folder = resolved[0].parent
            discovered: list[Path] = []
            for k in range(1, total_m + 1):
                cand = folder / f"{base} [phần {k}-{total_m}].json"
                if cand.is_file():
                    discovered.append(cand.resolve())
            if discovered:
                return discovered, folder / f"{base}.json"
        return resolved, resolved[0]

    m0 = _PART_STEM_RE.match(resolved[0].stem)
    default_target = (resolved[0].parent / f"{m0.group(1).strip()}.json") if m0 else resolved[0]
    return resolved, default_target


def _valid_box_from_entry(entry: dict[str, Any] | None) -> list[float] | None:
    """Validate bbox/box dict from Gen1 or Gen2 grounding and reject degenerate zero-area boxes."""
    if not isinstance(entry, dict):
        return None
    raw_list: list[Any] | None = None
    bbox = entry.get("bbox")
    if isinstance(bbox, list) and len(bbox) == 4:
        raw_list = bbox
    else:
        box = entry.get("box")
        if isinstance(box, dict):
            if all(k in box for k in ("left", "top", "right", "bottom")):
                raw_list = [box["left"], box["top"], box["right"], box["bottom"]]
            elif all(k in box for k in ("xmin", "ymin", "xmax", "ymax")):
                raw_list = [box["xmin"], box["ymin"], box["xmax"], box["ymax"]]
        elif isinstance(box, list) and len(box) == 4:
            raw_list = box
    if not raw_list or any(v is None for v in raw_list):
        return None
    parsed = parse_normalized_box(f"[{raw_list[0]}, {raw_list[1]}, {raw_list[2]}, {raw_list[3]}]")
    return round_box(parsed) if parsed is not None else None


def _pdf_page_tokens(pdf_doc: Any, pid: int, total_source_pages: int) -> set[str]:
    if pdf_doc is None or not (0 <= pid < total_source_pages):
        return set()
    try:
        return _norm_tokens(pdf_doc.load_page(pid).get_text("text"))
    except Exception:
        return set()


def _detect_gen1_index_base(
    splits: list[dict[str, Any]],
    g_map: dict[str, Any],
    remaining_expected: int,
    pdf_doc: Any,
    cum_offset: int,
    total_source_pages: int,
) -> int:
    """Deterministically detect whether Gen1 `split_level.page_number` is 0-based or 1-based."""
    pnums = [
        int(sp["page_number"])
        for sp in splits
        if isinstance(sp, dict) and str(sp.get("page_number", "")).lstrip("-").isdigit()
    ]
    if not pnums:
        return 0
    if 0 in pnums:
        return 0
    if max(pnums) >= remaining_expected:
        return 1

    # Ambiguous case (`0` absent and `max < remaining_expected`, e.g. missing last page):
    # compare native PDF text overlap across up to 8 non-empty pages.
    votes_1 = 0
    votes_0 = 0
    checked = 0
    for sp in splits:
        if checked >= 8:
            break
        if not isinstance(sp, dict) or not str(sp.get("page_number", "")).lstrip("-").isdigit():
            continue
        md = str(sp.get("markdown") or "")
        if len(md) < 60:
            continue
        md_toks = _norm_tokens(md)
        if len(md_toks) < 6:
            continue
        p = int(sp["page_number"])
        tok_1 = _pdf_page_tokens(pdf_doc, cum_offset + p - 1, total_source_pages)
        tok_0 = _pdf_page_tokens(pdf_doc, cum_offset + p, total_source_pages)
        if len(tok_1) < 10 and len(tok_0) < 10:
            continue
        checked += 1
        s1 = len(md_toks & tok_1)
        s0 = len(md_toks & tok_0)
        if s1 > s0:
            votes_1 += 1
        elif s0 > s1:
            votes_0 += 1
    if votes_1 != votes_0:
        return 1 if votes_1 > votes_0 else 0

    # Pure raster fallback: v3/v4 0-based `step3_merge` always writes `bbox` in grounding.
    sample_vals = list(g_map.values())[:20] if isinstance(g_map, dict) else []
    if any(isinstance(v, dict) and "bbox" in v for v in sample_vals):
        return 0
    return 1


def load_existing_pages(
    json_paths: list[Path],
    total_source_pages: int,
    pdf_doc: Any,
) -> dict[int, dict[str, Any]]:
    """Load pages from one or more Gen1/Gen2 JSON artifacts indexed by zero-based `global_pid`."""
    existing: dict[int, dict[str, Any]] = {}
    cum_offset = 0

    for jp in json_paths:
        data = json.loads(jp.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"existing JSON is not a JSON object: {jp}")

        structure = data.get("structure")
        if isinstance(structure, dict) and isinstance(structure.get("children"), list):
            full_md = str(data.get("markdown") or "")
            page_nodes = [pg for pg in structure["children"] if isinstance(pg, dict)]
            p1s = [int((pg.get("grounding") or {}).get("page", 0)) for pg in page_nodes]
            offset_here = 0 if (cum_offset > 0 and p1s and min(p1s) > cum_offset) else cum_offset
            for pg in page_nodes:
                g = pg.get("grounding") or {}
                p1 = int(g.get("page", 0))
                if p1 < 1:
                    continue
                global_pid = offset_here + (p1 - 1)
                if not (0 <= global_pid < total_source_pages):
                    continue
                rng = g.get("range") or {}
                p_start = int(rng.get("start", 0))
                p_end = int(rng.get("end", 0))
                raw_slice = full_md[p_start:p_end] if 0 <= p_start <= p_end <= len(full_md) else ""
                blocks: list[dict[str, Any]] = []
                for ch in pg.get("children") or []:
                    if not isinstance(ch, dict):
                        continue
                    cg = ch.get("grounding") or {}
                    cr = cg.get("range") or {}
                    cs, ce = int(cr.get("start", 0)), int(cr.get("end", 0))
                    ctext = full_md[cs:ce] if 0 <= cs <= ce <= len(full_md) else ""
                    cells: list[dict[str, Any]] = []
                    for cell in ch.get("children") or []:
                        if isinstance(cell, dict) and cell.get("type") == "table_cell":
                            cbox = _valid_box_from_entry(cell.get("grounding"))
                            if cbox is not None:
                                cells.append({
                                    "row": int(cell.get("row", 0)),
                                    "col": int(cell.get("col", 0)),
                                    "rowspan": int(cell.get("rowspan", 1)),
                                    "colspan": int(cell.get("colspan", 1)),
                                    "box": cbox,
                                })
                    atomic_lines: list[dict[str, Any]] = []
                    for ag in ch.get("atomic_grounding") or []:
                        if not isinstance(ag, dict):
                            continue
                        abox = _valid_box_from_entry(ag)
                        if abox is not None:
                            ar = ag.get("range") or {}
                            as_, ae_ = int(ar.get("start", 0)), int(ar.get("end", 0))
                            atext = full_md[as_:ae_] if 0 <= as_ <= ae_ <= len(full_md) else ""
                            atomic_lines.append({"box": abox, "text": atext, "conf": 1.0})
                    blocks.append({
                        "type": str(ch.get("type") or "text"),
                        "box": _valid_box_from_entry(cg),
                        "text": ctext,
                        "cells": cells,
                        "atomic": atomic_lines,
                    })
                existing[global_pid] = {
                    "is_gen2": True,
                    "raw_md": raw_slice,
                    "blocks": blocks,
                    "grounding": {},
                }
            cum_offset += len(page_nodes)
            continue

        splits = data.get("split_level")
        if isinstance(splits, list):
            g_map = data.get("grounding") or data.get("grounding_map") or {}
            if not isinstance(g_map, dict):
                g_map = {}
            pnums = [
                int(sp["page_number"])
                for sp in splits
                if isinstance(sp, dict) and str(sp.get("page_number", "")).lstrip("-").isdigit()
            ]
            if not pnums:
                continue
            if cum_offset > 0 and min(pnums) >= cum_offset:
                offset_here = 0
                if min(pnums) == cum_offset:
                    base = 0
                elif min(pnums) == cum_offset + 1:
                    base = 1
                else:
                    base = _detect_gen1_index_base(
                        splits, g_map, total_source_pages, pdf_doc, 0, total_source_pages
                    )
            else:
                offset_here = cum_offset
                rem_expected = max(1, total_source_pages - cum_offset)
                base = _detect_gen1_index_base(
                    splits, g_map, rem_expected, pdf_doc, cum_offset, total_source_pages
                )
            cells_by_chunk: dict[str, list[dict[str, Any]]] = {}
            for g_entry in g_map.values():
                if not isinstance(g_entry, dict) or g_entry.get("type") != "tableCell":
                    continue
                pos = g_entry.get("position")
                if not isinstance(pos, dict):
                    continue
                cid = str(pos.get("chunk_id") or "")
                if not cid:
                    continue
                cbox = _valid_box_from_entry(g_entry)
                if cbox is not None:
                    cells_by_chunk.setdefault(cid, []).append({
                        "row": int(pos.get("row", 0)),
                        "col": int(pos.get("col", 0)),
                        "rowspan": int(pos.get("rowspan", 1)),
                        "colspan": int(pos.get("colspan", 1)),
                        "box": cbox,
                    })
            for sp in splits:
                if not isinstance(sp, dict) or not str(sp.get("page_number", "")).lstrip("-").isdigit():
                    continue
                raw_pnum = int(sp["page_number"])
                sp_md = str(sp.get("markdown") or "")
                m_vs = _LEGACY_DIGIT_PNG_VS_RE.search(sp_md)
                if m_vs:
                    png_1b = int(m_vs.group(1))
                    if abs(png_1b - raw_pnum) > 1:
                        continue
                    global_pid = offset_here + (png_1b - 1)
                else:
                    global_pid = offset_here + (raw_pnum - base)
                if not (0 <= global_pid < total_source_pages):
                    continue
                if global_pid in existing and len(sp_md) <= len(str(existing[global_pid].get("raw_md") or "")):
                    continue
                existing[global_pid] = {
                    "is_gen2": False,
                    "raw_md": sp_md,
                    "blocks": None,
                    "grounding": g_map,
                    "cells_by_chunk": cells_by_chunk,
                    "raw_pnum": raw_pnum,
                }
            part_span = max(
                len(splits),
                (max(pnums) - base + 1) if offset_here == cum_offset else (max(pnums) - base + 1 - cum_offset),
            )
            cum_offset += max(0, part_span)
            continue

        raise ValueError(f"unsupported ADE JSON schema (missing structure and split_level): {jp}")

    return existing


def _nfc_and_cjk_tokens(text: str) -> list[str]:
    norm = unicodedata.normalize("NFC", text).lower()
    return re.findall(r"[a-zà-ỹ]{2,}", norm) + re.findall(r"[\u4e00-\u9fff]", norm)


def _is_noisy_scanner_ocr(text: str) -> bool:
    """Detect corrupted Tesseract/scanner OCR text layers (Greek, digit-in-word, or symbol/single-char mojibake)."""
    if not text:
        return False
    if len(re.findall(r"[\u0370-\u03ff]", text)) >= 2:
        return True
    norm = unicodedata.normalize("NFC", text).lower()
    raw_words = _ALNUM_WORD_RE.findall(norm)
    if len(raw_words) >= 20:
        mixed_alnum = sum(1 for w in raw_words if any(c.isalpha() for c in w) and any(c.isdigit() for c in w))
        if (mixed_alnum / len(raw_words)) >= 0.05:
            return True
    non_ws = re.sub(r"\s+", "", norm)
    if len(non_ws) >= 120:
        alpha_cjk_chars = (
            sum(len(w) for w in re.findall(r"[a-zà-ỹ]{2,}", norm))
            + len(re.findall(r"[\u4e00-\u9fff]", norm))
        )
        if (alpha_cjk_chars / len(non_ws)) < 0.48:
            return True
        non_cjk_toks = [t for t in norm.split() if not re.search(r"[\u4e00-\u9fff]", t)]
        if len(non_cjk_toks) >= 30:
            one_char = sum(1 for t in non_cjk_toks if len(re.sub(r"[^\w]", "", t)) <= 1)
            if (one_char / len(non_cjk_toks)) > 0.35:
                return True
    return False


def _is_clean_vn_pdf_text(text: str) -> tuple[bool, set[str]]:
    """Return (True, unique_vn_diacritic_words) only for clean native Unicode Vietnamese PDF text."""
    norm = unicodedata.normalize("NFC", text).lower()
    raw_words = _ALNUM_WORD_RE.findall(norm)
    alpha_words = re.findall(r"[a-zà-ỹ]{2,}", norm)
    if len(raw_words) < 35 or len(alpha_words) < 35:
        return False, set()
    mixed_alnum = sum(1 for w in raw_words if any(c.isalpha() for c in w) and any(c.isdigit() for c in w))
    if (mixed_alnum / len(raw_words)) >= 0.06:
        return False, set()
    vn_words = [w for w in alpha_words if _STRICT_VN_DIACRITIC_RE.search(w)]
    if len(vn_words) < 15 or (len(vn_words) / len(alpha_words)) < 0.28:
        return False, set()
    return True, set(vn_words)


def _clean_native_pdf_text(raw_text: str) -> tuple[str, int, bool, bool]:
    """Return (cleaned_text, char_count, is_ctrl_mojibake, is_tcvn3) stripping watermarks/leaders/border spam."""
    is_ctrl, is_tcvn = is_corrupt_pdf_text_layer(raw_text)
    if is_ctrl:
        return "", 0, True, is_tcvn
    kept: list[str] = []
    for line in raw_text.splitlines():
        ln_nfc = unicodedata.normalize("NFC", line)
        if WATERMARK_URL_LINE_RE.search(ln_nfc) or WATERMARK_BANNER_RE.search(ln_nfc):
            continue
        cleaned_ln = REPEATED_CHAR_RUN_RE.sub("", LEADER_PUNCT_RE.sub("", ln_nfc))
        kept.append(cleaned_ln)
    joined = "\n".join(kept)
    return joined, len(re.sub(r"\s+", "", joined)), False, is_tcvn


def _extract_grounded_coverage_boxes(rec: dict[str, Any]) -> list[list[float]]:
    """Return validated normalized boxes `[x0, y0, x1, y1]` for grounded blocks, rejecting inflated fake boxes."""
    if not isinstance(rec, dict):
        return []
    visual_types = {
        "figure",
        "table",
        "logo",
        "attestation",
        "scan_code",
        "card",
        "diagram",
        "chunkfigure",
        "chunktable",
        "chunklogo",
        "chunkattestation",
        "chunkscancode",
    }
    boxes: list[list[float]] = []

    def _accept(box: list[float] | None, is_visual: bool, text: str) -> None:
        if box is None:
            return
        if is_visual:
            boxes.append(box)
            return
        bchars = extract_visible_body_chars(text)
        if bchars < 1:
            return
        bw = box[2] - box[0]
        bh = box[3] - box[1]
        area = bw * bh
        max_area = max(0.18, min(0.78, 0.0018 * bchars))
        shape_ok = (bw <= 0.22) or (bh <= max(0.30, min(0.88, 0.035 * max(1.0, bchars / 8.0))))
        if area <= max_area and shape_ok:
            boxes.append(box)

    if rec.get("is_gen2"):
        for blk in rec.get("blocks") or []:
            if not isinstance(blk, dict):
                continue
            box = _valid_box_from_entry(blk)
            btype = str(blk.get("type") or "text").lower()
            _accept(box, btype in visual_types, str(blk.get("text") or ""))
        return boxes

    raw_md = str(rec.get("raw_md") or "")
    g_map = rec.get("grounding")
    if not isinstance(g_map, dict):
        g_map = {}
    matches = list(_ANCHOR_RE.finditer(raw_md))
    for idx, m in enumerate(matches):
        aid = m.group(1)
        inline_box = m.group(2)
        end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_md)
        chunk_text = raw_md[m.end():end_pos]
        g_entry = g_map.get(aid)
        box = _valid_box_from_entry(g_entry if isinstance(g_entry, dict) else None)
        if box is None and inline_box:
            parsed = parse_normalized_box(inline_box)
            box = round_box(parsed) if parsed is not None else None
        g_type = str((g_entry or {}).get("type") or "").lower() if isinstance(g_entry, dict) else ""
        is_visual = (
            g_type in visual_types
            or bool(_TABLE_HTML_RE.search(chunk_text))
            or bool(iter_ontology_blocks(chunk_text))
        )
        _accept(box, is_visual, chunk_text)
    return boxes


def _page_ink_stats(
    pdf_page: Any,
    *,
    x_margin: float = 0.08,
    y_margin: float = 0.08,
    mask_boxes: list[list[float]] | None = None,
) -> tuple[float, int]:
    """Fast 36-DPI inner-margin background-adaptive ink density + horizontal text-line band count."""
    import fitz

    pix = pdf_page.get_pixmap(matrix=fitz.Matrix(0.5, 0.5), colorspace=fitz.csGRAY, alpha=False)
    try:
        w, h = int(pix.width), int(pix.height)
        if w < 10 or h < 10:
            return 0.0, 0
        x0 = int(w * x_margin)
        x1 = max(x0 + 1, int(w * (1.0 - x_margin)))
        y0 = int(h * y_margin)
        y1 = max(y0 + 1, int(h * (1.0 - y_margin)))
        pad_x, pad_y = 0.025, 0.022
        masked_rects: list[tuple[int, int, int, int]] = []
        if mask_boxes:
            for box in mask_boxes:
                if not (isinstance(box, (list, tuple)) and len(box) == 4):
                    continue
                mx0 = max(x0, int(w * max(0.0, float(box[0]) - pad_x)))
                mx1 = min(x1, int(w * min(1.0, float(box[2]) + pad_x)) + 1)
                my0 = max(y0, int(h * max(0.0, float(box[1]) - pad_y)))
                my1 = min(y1, int(h * min(1.0, float(box[3]) + pad_y)) + 1)
                if mx0 < mx1 and my0 < my1:
                    masked_rects.append((mx0, my0, mx1, my1))
        samples = pix.samples
        try:
            import numpy as np

            arr = np.frombuffer(samples, dtype=np.uint8).reshape((h, w))
            sub = arr[y0:y1, x0:x1]
            non_margin = sub[sub < 248]
            bg = float(np.percentile(non_margin if non_margin.size > sub.size * 0.25 else sub, 75))
            cutoff = min(200.0, max(50.0, bg - 35.0))
            try:
                import cv2

                bw_local = cv2.adaptiveThreshold(
                    sub, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 15, 18
                )
                inner = ((bw_local > 0) | (sub < max(40.0, cutoff - 25.0))) & (sub < cutoff)
            except ImportError:
                inner = sub < cutoff
            if masked_rects:
                inner = inner.copy()
                for mx0, my0, mx1, my1 in masked_rects:
                    inner[my0 - y0 : my1 - y0, mx0 - x0 : mx1 - x0] = False
            dark_ratio = float(inner.mean())
            row_dark = inner.mean(axis=1) > 0.015
            bands = int(np.sum(row_dark & ~np.concatenate(([False], row_dark[:-1]))))
            return dark_ratio, bands
        except ImportError:
            row_w = x1 - x0
            total = (y1 - y0) * row_w
            mv = memoryview(samples)
            vals = [mv[yy * w + xx] for yy in range(y0, y1, 2) for xx in range(x0, x1, 2)]
            non_margin_vals = [v for v in vals if v < 248]
            sample_bg = sorted(non_margin_vals if len(non_margin_vals) > len(vals) * 0.25 else vals)
            bg_py = sample_bg[int(len(sample_bg) * 0.75)] if sample_bg else 255
            cutoff_py = min(200, max(50, bg_py - 35))
            dark = 0
            bands = 0
            prev_active = False
            thresh = max(1, int(row_w * 0.015))
            for yy in range(y0, y1):
                row_off = yy * w
                row_masks = [(mx0, mx1) for mx0, my0, mx1, my1 in masked_rects if my0 <= yy < my1]
                row_dark_px = 0
                for xx in range(x0, x1):
                    if row_masks and any(mx0 <= xx < mx1 for mx0, mx1 in row_masks):
                        continue
                    if mv[row_off + xx] < cutoff_py:
                        row_dark_px += 1
                dark += row_dark_px
                active = row_dark_px > thresh
                if active and not prev_active:
                    bands += 1
                prev_active = active
            return dark / max(1, total), bands
    finally:
        del pix


def _is_faint_watermark_core(pdf_page: Any, *, strong_cutoff: int = 155, max_ratio: float = 0.002) -> bool:
    """Return True when the inner body region (`x=0.08..0.92, y=0.12..0.88`) has no real dark foreground ink."""
    import fitz

    pix = pdf_page.get_pixmap(matrix=fitz.Matrix(0.5, 0.5), colorspace=fitz.csGRAY, alpha=False)
    try:
        w, h = int(pix.width), int(pix.height)
        if w < 10 or h < 10:
            return True
        x0, x1 = int(w * 0.08), max(int(w * 0.08) + 1, int(w * 0.92))
        y0, y1 = int(h * 0.12), max(int(h * 0.12) + 1, int(h * 0.88))
        samples = pix.samples
        try:
            import numpy as np

            arr = np.frombuffer(samples, dtype=np.uint8).reshape((h, w))
            core = arr[y0:y1, x0:x1]
            return float((core < strong_cutoff).mean()) < max_ratio
        except ImportError:
            mv = memoryview(samples)
            total = max(1, (y1 - y0) * (x1 - x0))
            strong = sum(1 for yy in range(y0, y1) for xx in range(x0, x1) if mv[yy * w + xx] < strong_cutoff)
            return (strong / total) < max_ratio
    finally:
        del pix


def audit_existing_pages(
    existing_by_pid: dict[int, dict[str, Any]],
    pdf_doc: Any,
    total_source_pages: int,
) -> dict[str, Any]:
    """Audit every source page (0..N-1) against the existing JSON using pure geometry + native Unicode checks."""
    salvaged_pids: list[int] = []
    defective_pids: list[int] = []
    defects_by_page_1based: dict[int, str] = {}
    defect_counts: dict[str, int] = {}

    def _flag(pid: int, reason: str) -> None:
        defective_pids.append(pid)
        defects_by_page_1based[pid + 1] = reason
        defect_counts[reason] = defect_counts.get(reason, 0) + 1

    scan_densities: list[float] = []
    scan_candidates: list[tuple[int, int, bool, bool, bool, bool]] = []
    scan_step = max(1, total_source_pages // 35)

    for global_pid in range(total_source_pages):
        rec = existing_by_pid.get(global_pid)
        if rec is None:
            _flag(global_pid, "missing_page")
            continue

        raw_md = unicodedata.normalize("NFC", str(rec.get("raw_md") or ""))
        if "missing_due_to_step2_failure" in raw_md or _QA_WARNING_RE.search(raw_md):
            _flag(global_pid, "step2_failure")
            continue
        if THOUGHT_LEAK_RE.search(raw_md) or has_leaked_vision_source(raw_md):
            _flag(global_pid, "thought_leak")
            continue

        has_md_table = bool(_MD_TABLE_RE.search(raw_md))
        n_tbl = len(_TABLE_HTML_RE.findall(raw_md))
        n_tbl_id = len(_TABLE_ID_RE.findall(raw_md))
        n_td = len(_TD_TAG_RE.findall(raw_md))
        n_td_id = len(_TD_WITH_ID_RE.findall(raw_md))
        if has_md_table or (n_tbl > n_tbl_id) or (n_td > n_td_id) or (n_tbl == 0 and n_td > 0):
            _flag(global_pid, "ungrounded_table")
            continue

        pdf_page = pdf_doc.load_page(global_pid)
        raw_pdf_text = pdf_page.get_text("text") or ""
        cleaned_pdf_text, pdf_native_chars, is_ctrl_mojibake, is_tcvn3 = _clean_native_pdf_text(raw_pdf_text)

        md_no_wm = REPEATED_CHAR_RUN_RE.sub(
            "", WATERMARK_BANNER_RE.sub("", WATERMARK_URL_LINE_RE.sub("", raw_md))
        )
        visible_body_chars = extract_visible_body_chars(md_no_wm)
        has_html_table = n_tbl > 0
        if rec.get("is_gen2"):
            blocks = rec.get("blocks") or []
            block_types = {str(b.get("type") or "") for b in blocks}
            has_non_margin_ontology = bool(
                block_types & {"figure", "logo", "attestation", "scan_code", "card"}
            )
            has_figure_ontology = "figure" in block_types
        else:
            onts = iter_ontology_blocks(raw_md)
            ont_kinds = {kind for kind, _ in onts}
            has_non_margin_ontology = bool(
                ont_kinds & {"figure", "diagram", "logo", "attestation", "scan_code", "card"}
            )
            has_figure_ontology = bool(ont_kinds & {"figure", "diagram"})

        if pdf_native_chars >= 30 and not is_ctrl_mojibake:
            if visible_body_chars == 0 and (not has_non_margin_ontology or pdf_native_chars >= 200):
                _flag(global_pid, "empty_page")
                continue
            is_legacy_or_noisy = is_tcvn3 or _is_noisy_scanner_ocr(cleaned_pdf_text)
            if not has_figure_ontology:
                trunc_ratio = 0.38 if is_legacy_or_noisy else 0.52
                if visible_body_chars < max(15, int(pdf_native_chars * trunc_ratio)):
                    _flag(global_pid, "truncated_text")
                    continue
                if not is_legacy_or_noisy and visible_body_chars < int(pdf_native_chars * 0.75):
                    ptoks = _nfc_and_cjk_tokens(cleaned_pdf_text)
                    if len(ptoks) >= 40:
                        mtoks = set(_nfc_and_cjk_tokens(md_no_wm))
                        tail = ptoks[-max(7, len(ptoks) // 5):]
                        if (sum(1 for t in tail if t in mtoks) / len(tail)) < 0.20:
                            _flag(global_pid, "dropped_bottom_text")
                            continue
            if not is_legacy_or_noisy and pdf_native_chars >= 160:
                ok_vn, p_vn = _is_clean_vn_pdf_text(cleaned_pdf_text)
                if ok_vn and len(p_vn) >= 12:
                    m_norm = unicodedata.normalize("NFC", raw_md).lower()
                    m_vn = {
                        w for w in re.findall(r"[a-zà-ỹ]{2,}", m_norm)
                        if _STRICT_VN_DIACRITIC_RE.search(w)
                    }
                    shared = len(p_vn & m_vn)
                    if (shared / len(p_vn)) < 0.35 and shared < 15:
                        _flag(global_pid, "edition_mismatch")
                        continue
            salvaged_pids.append(global_pid)
            continue

        # Scanned / corrupt-font / blank page path (pure pixel geometry, zero external OCR)
        raw_pdf_non_ws = len(re.sub(r"\s+", "", raw_pdf_text))
        raw_md_chars = extract_visible_body_chars(raw_md)
        stripped_wm_chars = max(0, raw_pdf_non_ws - pdf_native_chars)
        is_wm_only_marginalia = (
            not is_ctrl_mojibake
            and (
                (raw_pdf_non_ws >= 10 and pdf_native_chars == 0 and raw_md_chars >= 10)
                or (stripped_wm_chars >= 20 and pdf_native_chars <= 25)
            )
        )
        if visible_body_chars >= 120 and not has_figure_ontology and not has_html_table:
            if len(scan_densities) < 35 and (global_pid % scan_step == 0):
                dr_s, _ = _page_ink_stats(pdf_page)
                if dr_s >= 0.020:
                    scan_densities.append(visible_body_chars / dr_s)
        if not has_figure_ontology and (visible_body_chars == 0 or (not has_html_table and visible_body_chars < 380)):
            scan_candidates.append(
                (global_pid, visible_body_chars, has_non_margin_ontology, has_figure_ontology, has_html_table, is_wm_only_marginalia)
            )
        else:
            salvaged_pids.append(global_pid)

    med_chars_per_ink = float(median(scan_densities)) if len(scan_densities) >= 5 else None
    for global_pid, vis_chars, has_non_margin_ont, _has_fig, has_tbl, is_wm_only in scan_candidates:
        pdf_page = pdf_doc.load_page(global_pid)
        dark_ink, ink_bands = _page_ink_stats(pdf_page)
        if (
            is_wm_only
            and vis_chars <= 25
            and dark_ink < 0.045
            and ink_bands <= 8
            and _is_faint_watermark_core(pdf_page)
        ):
            salvaged_pids.append(global_pid)
            continue
        if vis_chars == 0 and not has_non_margin_ont:
            if is_wm_only and dark_ink < 0.045 and ink_bands <= 8:
                salvaged_pids.append(global_pid)
                continue
            if dark_ink >= 0.006 or (dark_ink >= 0.0035 and ink_bands >= 2):
                core_dark, _ = _page_ink_stats(pdf_page, x_margin=0.24, y_margin=0.14)
                if core_dark < 0.005 and core_dark < dark_ink * 0.20:
                    salvaged_pids.append(global_pid)
                    continue
                _flag(global_pid, "empty_page")
                continue
        elif not has_tbl:
            low_char_suspect = ink_bands >= 6 and dark_ink >= 0.025 and vis_chars < 55
            low_density_suspect = (
                med_chars_per_ink is not None
                and ink_bands >= 10
                and dark_ink >= 0.040
                and (vis_chars / dark_ink) < 0.36 * med_chars_per_ink
            )
            if low_char_suspect or low_density_suspect:
                if vis_chars >= 4:
                    cov_boxes = _extract_grounded_coverage_boxes(existing_by_pid.get(global_pid) or {})
                    if cov_boxes:
                        uncov_ink, uncov_bands = _page_ink_stats(pdf_page, mask_boxes=cov_boxes)
                        if uncov_ink < 0.010 and uncov_bands <= 2:
                            salvaged_pids.append(global_pid)
                            continue
                _flag(global_pid, "truncated_scan")
                continue
        salvaged_pids.append(global_pid)

    salvaged_pids.sort()
    defective_pids.sort()
    return {
        "total_pages": total_source_pages,
        "salvaged_pids": salvaged_pids,
        "defective_pids": defective_pids,
        "defects_by_page_1based": defects_by_page_1based,
        "defect_counts": defect_counts,
    }


def _rewrite_table_and_cell_ids(html_text: str, local_pid: int, counters: dict[str, int]) -> str:
    """Assign unique collision-free `{local_pid}-t*` and `{local_pid}-c*` IDs to tables and cells."""

    def _set_tag_id(tag_str: str, new_id: str) -> str:
        if _ID_ATTR_RE.search(tag_str):
            return _ID_ATTR_RE.sub(rf"\1'{new_id}'", tag_str, count=1)
        return re.sub(r"^(<[a-zA-Z0-9]+)", rf"\1 id='{new_id}'", tag_str, count=1)

    def _repl_table(m: re.Match[str]) -> str:
        tid = f"{local_pid}-t{counters['t']}"
        counters["t"] += 1
        return _set_tag_id(m.group(0), tid)

    def _repl_td(m: re.Match[str]) -> str:
        cid = f"{local_pid}-c{counters['c']}"
        counters["c"] += 1
        return _set_tag_id(m.group(0), cid)

    out = _TABLE_HTML_RE.sub(_repl_table, html_text)
    out = _TD_TAG_RE.sub(_repl_td, out)
    return out


def rehydrate_salvaged_page(
    rec: dict[str, Any],
    local_pid: int,
) -> tuple[str, dict[str, Any] | None]:
    """Rebuild canonical page markdown (without VISION_SOURCE) + optional synthetic CV scaffold."""
    counters = {"a": 0, "t": 0, "c": 0}
    synth_tables: list[dict[str, Any]] = []
    synth_lines: list[dict[str, Any]] = []

    if rec.get("is_gen2"):
        blocks = rec.get("blocks") or []
        if not blocks:
            return "<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n", None
        parts: list[str] = []
        for blk in blocks:
            b_type = str(blk.get("type") or "text")
            b_box = blk.get("box")
            b_text = str(blk.get("text") or "").strip()
            if not b_text:
                continue
            aid = f"{local_pid}-{counters['a']}"
            counters["a"] += 1
            box_attr = f" box='[{b_box[0]}, {b_box[1]}, {b_box[2]}, {b_box[3]}]'" if b_box else ""

            if b_type == "figure":
                fm = _GEN2_FIGURE_RE.match(b_text)
                if fm:
                    subtype = (fm.group(1) or "").strip()
                    desc = fm.group(2).strip()
                    rendered = f"<:: [{subtype}] {desc} : figure ::>" if subtype else f"<:: {desc} : figure ::>"
                else:
                    rendered = f"<:: {b_text} : figure ::>"
            elif b_type in {"marginalia", "logo", "attestation", "scan_code", "card"}:
                rendered = f"<:: {b_text} : {b_type} ::>"
            elif b_type == "table":
                rendered = _rewrite_table_and_cell_ids(b_text, local_pid, counters)
                if b_box and blk.get("cells"):
                    synth_tables.append({
                        "box": b_box,
                        "grid_type": "ruled",
                        "cells": blk["cells"],
                    })
            else:
                rendered = (
                    _rewrite_table_and_cell_ids(b_text, local_pid, counters)
                    if (_TABLE_HTML_RE.search(b_text) or _TD_TAG_RE.search(b_text))
                    else b_text
                )

            for ag in blk.get("atomic") or []:
                if ag.get("box"):
                    synth_lines.append(ag)
            parts.append(f"<a id='{aid}'{box_attr}></a>\n{rendered}")

        if not parts:
            return "<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n", None
        scaf = (
            {
                "page_id": local_pid,
                "text_source": "salvaged",
                "tables": synth_tables,
                "lines": synth_lines,
                "blocks": [],
                "visual_blobs": [],
            }
            if (synth_tables or synth_lines)
            else None
        )
        return "\n\n".join(parts) + "\n", scaf

    # Gen1 (`split_level` + `grounding`)
    cleaned = _VISION_SOURCE_RE.sub("", str(rec.get("raw_md") or ""))
    cleaned = _QA_WARNING_RE.sub("", cleaned)
    if _BLANK_PAGE_RE.search(cleaned) or not _HTML_COMMENT_RE.sub("", cleaned).strip():
        return "<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n", None

    g_map = rec.get("grounding") or {}
    tbl_wrap_seq = 0

    def _normalize_legacy_table_anchors(m: re.Match[str]) -> str:
        nonlocal tbl_wrap_seq
        lead_anchor = m.group(1) or ""
        table_block = m.group(2)

        boxes: list[list[float]] = []
        t_id_match = _TABLE_TAG_ID_VAL_RE.search(table_block)
        if t_id_match and isinstance(g_map, dict):
            tb = _valid_box_from_entry(g_map.get(t_id_match.group(1)))
            if tb is not None:
                boxes.append(tb)
        for inner_m in _ANCHOR_RE.finditer(table_block):
            in_box = parse_normalized_box(inner_m.group(2)) if inner_m.group(2) else None
            if in_box is None and isinstance(g_map, dict):
                in_box = _valid_box_from_entry(g_map.get(inner_m.group(1)))
            if in_box is not None:
                boxes.append(round_box(in_box))

        stripped_table = _ANCHOR_RE.sub("", table_block)
        union_box: list[float] | None = None
        if boxes:
            union_box = round_box([
                min(b[0] for b in boxes),
                min(b[1] for b in boxes),
                max(b[2] for b in boxes),
                max(b[3] for b in boxes),
            ])

        if lead_anchor:
            # Keep existing leading anchor; attach union box if leading anchor had no box in inline/g_map
            if union_box is not None:
                lm = _ANCHOR_RE.search(lead_anchor)
                if lm:
                    has_lead_box = bool(
                        (lm.group(2) and parse_normalized_box(lm.group(2)))
                        or (isinstance(g_map, dict) and _valid_box_from_entry(g_map.get(lm.group(1))))
                    )
                    if not has_lead_box:
                        lead_anchor = (
                            f"<a id='{lm.group(1)}' box='[{union_box[0]}, {union_box[1]}, {union_box[2]}, {union_box[3]}]'></a>\n"
                        )
            return f"{lead_anchor}{stripped_table}"

        wrap_id = f"__tbl_wrap_{tbl_wrap_seq}"
        tbl_wrap_seq += 1
        box_attr = (
            f" box='[{union_box[0]}, {union_box[1]}, {union_box[2]}, {union_box[3]}]'"
            if union_box is not None
            else ""
        )
        return f"<a id='{wrap_id}'{box_attr}></a>\n{stripped_table}"

    cleaned = _TABLE_BLOCK_RE.sub(_normalize_legacy_table_anchors, cleaned)

    old_anchor_boxes: dict[str, list[float]] = {}
    old_anchor_ids: set[str] = set()

    def _repl_anchor(m: re.Match[str]) -> str:
        old_id = m.group(1)
        inline_raw = m.group(2)
        inline_box = parse_normalized_box(inline_raw) if inline_raw else None
        g_entry = g_map.get(old_id) if isinstance(g_map.get(old_id), dict) else None
        box = round_box(inline_box) if inline_box is not None else _valid_box_from_entry(g_entry)
        new_id = f"{local_pid}-{counters['a']}"
        counters["a"] += 1
        old_anchor_ids.add(old_id)
        if box is not None:
            old_anchor_boxes[old_id] = box
        if isinstance(g_entry, dict) and isinstance(g_entry.get("atomic_grounding"), list):
            for ag in g_entry["atomic_grounding"]:
                abox = _valid_box_from_entry(ag)
                if abox is not None:
                    synth_lines.append({"box": abox, "text": "", "conf": 1.0})
        if box is not None:
            return f"<a id='{new_id}' box='[{box[0]}, {box[1]}, {box[2]}, {box[3]}]'></a>"
        return f"<a id='{new_id}'></a>"

    rewritten = _ANCHOR_RE.sub(_repl_anchor, cleaned)
    if counters["a"] == 0:
        rewritten = f"<a id='{local_pid}-0'></a>\n{rewritten.strip()}"
    rewritten = _rewrite_table_and_cell_ids(rewritten, local_pid, counters)

    cells_by_chunk = rec.get("cells_by_chunk") or {}
    if old_anchor_boxes and isinstance(cells_by_chunk, dict):
        for old_cid, box in old_anchor_boxes.items():
            cell_list = cells_by_chunk.get(old_cid)
            if cell_list:
                synth_tables.append({
                    "box": box,
                    "grid_type": "ruled",
                    "cells": cell_list,
                })

    scaf = (
        {
            "page_id": local_pid,
            "text_source": "salvaged",
            "tables": synth_tables,
            "lines": synth_lines,
            "blocks": [],
            "visual_blobs": [],
        }
        if (synth_tables or synth_lines)
        else None
    )
    return rewritten.strip() + "\n", scaf
