#!/usr/bin/env python3
"""Fast PDF triage and specialized visual pre-processors for the 3-tier hybrid pipeline.

Provides:
  1. triage_pdf(): <0.5s zero-LLM book profiler (digital vs illustrated vs clean_scan vs heavy_mixed,
     dominant language zh/vi/en, handwriting heuristic, priority rank).
  2. detect_cross_gutter_spreads() + join_cross_gutter_pairs_to_pdf(): lossless joining for
     illustrated encyclopedia facing pages (DK / NatGeo / Big Picture Press) whose artwork bleeds
     continuously across the center spine gutter.
  3. split_rgb_overprint_channels(): 3-layer ink separation (Red/Green/Blue filter views) for
     Carnovsky-style RGB overprint books (Illuminatlas / Illuminature).
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any

import cv2
import fitz
import numpy as np

SKILL_SCRIPTS = Path(__file__).resolve().parent.parent
if str(SKILL_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SKILL_SCRIPTS))

from lib.ade_grounding import is_corrupt_pdf_text_layer  # type: ignore[import-not-found]

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
VI_DIACRITIC_RE = re.compile(
    r"[àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
    r"ÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴĐ]"
)
HANDWRITING_NAME_RE = re.compile(r"手抄|手稿|手寫|手写|viết\s*tay|manuscript", re.IGNORECASE)
RGB_OVERPRINT_NAME_RE = re.compile(r"illuminatlas|illuminature|illuminanatomy|illumanatomy|carnovsky", re.IGNORECASE)


def detect_dominant_lang(text_sample: str, filename_hint: str = "") -> str:
    """Detect dominant language ('zh', 'vi', or 'en') from extracted text + filename."""
    text_sample = unicodedata.normalize("NFC", text_sample or "")
    filename_hint = unicodedata.normalize("NFC", filename_hint or "")
    cjk_text = len(CJK_RE.findall(text_sample))
    vi_text = len(VI_DIACRITIC_RE.findall(text_sample))
    cjk_name = len(CJK_RE.findall(filename_hint))
    vi_name = len(VI_DIACRITIC_RE.findall(filename_hint))

    if cjk_text >= 25 and cjk_text >= vi_text * 2:
        return "zh"
    if vi_text >= 6:
        return "vi"
    if len(text_sample.strip()) < 60:
        # Pure scan PDF: fall back to filename characters
        if cjk_name >= 2 and vi_name == 0:
            return "zh"
        if vi_name >= 1:
            return "vi"
    if cjk_text > 5 and vi_text == 0:
        return "zh"
    if vi_name >= 2 and cjk_text == 0:
        return "vi"
    return "en"


def has_language_evidence(text_sample: str, filename_hint: str = "") -> bool:
    """False for a pure scan with an ASCII name, where detect_dominant_lang only falls back to 'en'."""
    hint = unicodedata.normalize("NFC", filename_hint or "")
    return len((text_sample or "").strip()) >= 60 or bool(CJK_RE.search(hint) or VI_DIACRITIC_RE.search(hint))


def triage_pdf(pdf_path: Path, filename_hint: str = "") -> dict[str, Any]:
    """Sample up to 15 evenly spaced pages with PyMuPDF (<0.5s, 0 LLM tokens)."""
    hint = filename_hint or pdf_path.name
    doc = fitz.open(str(pdf_path))
    try:
        total = doc.page_count
        if total == 0:
            return {
                "total_pages": 0,
                "digital_clean_ratio": 0.0,
                "illustrated_digital_ratio": 0.0,
                "scan_ratio": 0.0,
                "dominant_lang": detect_dominant_lang("", hint),
                "lang_known": has_language_evidence("", hint),
                "is_handwritten": bool(HANDWRITING_NAME_RE.search(hint)),
                "is_rgb_overprint": bool(RGB_OVERPRINT_NAME_RE.search(hint)),
                "category": "heavy_mixed",
                "priority_rank": 3,
            }

        n_samples = min(15, total)
        if n_samples == total:
            idxs = list(range(total))
        else:
            idxs = sorted({int(round(i * (total - 1) / (n_samples - 1))) for i in range(n_samples)})

        n_digital_clean = 0
        n_illustrated_digital = 0
        n_scan = 0
        n_complex = 0
        text_chunks: list[str] = []

        for idx in idxs:
            page = doc.load_page(idx)
            txt = (page.get_text("text") or "").strip()
            imgs = page.get_images(full=False)
            corrupt = bool(txt) and any(is_corrupt_pdf_text_layer(txt))

            p_area = max(1.0, float(page.rect.width * page.rect.height))
            max_img_ratio = 0.0
            if imgs:
                try:
                    for info in page.get_image_info():
                        bx = info.get("bbox")
                        if bx:
                            ia = max(0.0, (bx[2] - bx[0]) * (bx[3] - bx[1]))
                            max_img_ratio = max(max_img_ratio, ia / p_area)
                except Exception:
                    max_img_ratio = 0.15

            # Searchable-scan PDF guard: a full-page raster image (>=70% page area) means the page
            # is a scan with an invisible OCR layer (often garbage like ABBYY/Tesseract), NEVER True-PDF!
            is_fullpage_scan = max_img_ratio >= 0.70

            if is_fullpage_scan or len(txt) < 20 or corrupt:
                n_scan += 1
            elif len(txt) >= 35:
                text_chunks.append(txt[:800])
                if max_img_ratio >= 0.08:
                    n_illustrated_digital += 1
                else:
                    n_digital_clean += 1
            else:
                n_complex += 1

        denom = max(1, len(idxs))
        digital_clean_ratio = round(n_digital_clean / denom, 3)
        illustrated_digital_ratio = round(n_illustrated_digital / denom, 3)
        scan_ratio = round(n_scan / denom, 3)
        combined_text = "\n".join(text_chunks)
        dominant_lang = detect_dominant_lang(combined_text, hint)
        is_handwritten = bool(HANDWRITING_NAME_RE.search(hint))
        is_rgb_overprint = bool(RGB_OVERPRINT_NAME_RE.search(hint))

        if is_handwritten or is_rgb_overprint:
            category = "heavy_mixed"
            priority_rank = 3
        elif digital_clean_ratio >= 0.85:
            category = "pure_digital"
            priority_rank = 0
        elif scan_ratio >= 0.65:
            category = "clean_scan"
            priority_rank = 1
        elif (digital_clean_ratio + illustrated_digital_ratio) >= 0.75:
            category = "illustrated_digital"
            priority_rank = 2
        else:
            category = "heavy_mixed"
            priority_rank = 3

        return {
            "total_pages": total,
            "sampled_pages": len(idxs),
            "digital_clean_ratio": digital_clean_ratio,
            "illustrated_digital_ratio": illustrated_digital_ratio,
            "scan_ratio": scan_ratio,
            "dominant_lang": dominant_lang,
            "lang_known": has_language_evidence(combined_text, hint),
            "is_handwritten": is_handwritten,
            "is_rgb_overprint": is_rgb_overprint,
            "category": category,
            "priority_rank": priority_rank,
        }
    finally:
        doc.close()


def detect_cross_gutter_spreads(
    pdf_path: Path,
    *,
    start_even_offset: int = 1,
    non_white_min: float = 0.40,
    corr_min: float = 0.78,
) -> list[tuple[int, int]]:
    """Detect facing portrait pairs (p, p+1) whose artwork bleeds continuously across the inner gutter.

    For DK / NatGeo / Big Picture Press encyclopedias (page 0 is cover, so facing pairs are
    typically (1,2), (3,4), ... when start_even_offset=1, or (0,1), (2,3) when 0).
    """
    doc = fitz.open(str(pdf_path))
    pairs: list[tuple[int, int]] = []
    try:
        n = doc.page_count
        p = start_even_offset
        while p + 1 < n:
            pa = doc.load_page(p)
            pb = doc.load_page(p + 1)
            # Only consider portrait facing pages of similar height
            if pa.rect.width > pa.rect.height * 1.15 or pb.rect.width > pb.rect.height * 1.15:
                p += 2
                continue
            if abs(pa.rect.height - pb.rect.height) / max(1.0, pa.rect.height) > 0.08:
                p += 2
                continue

            pix_a = pa.get_pixmap(dpi=72, alpha=False)
            pix_b = pb.get_pixmap(dpi=72, alpha=False)
            img_a = np.frombuffer(pix_a.samples, dtype=np.uint8).reshape(pix_a.height, pix_a.width, pix_a.n)
            img_b = np.frombuffer(pix_b.samples, dtype=np.uint8).reshape(pix_b.height, pix_b.width, pix_b.n)

            # Match height and extract inner 2% gutter strips (right edge of left page, left edge of right page)
            h = min(img_a.shape[0], img_b.shape[0])
            sw_a = max(2, int(round(img_a.shape[1] * 0.02)))
            sw_b = max(2, int(round(img_b.shape[1] * 0.02)))
            strip_a = img_a[:h, -sw_a:, :3].mean(axis=1).astype(np.float32)  # (h, 3)
            strip_b = img_b[:h, :sw_b, :3].mean(axis=1).astype(np.float32)   # (h, 3)

            # Fraction of rows along the spine edge that contain non-white artwork (<240 brightness)
            nw_a = float((strip_a.mean(axis=1) < 240.0).mean())
            nw_b = float((strip_b.mean(axis=1) < 240.0).mean())
            if nw_a >= non_white_min and nw_b >= non_white_min:
                va = strip_a.reshape(-1)
                vb = strip_b.reshape(-1)
                # Combine cosine similarity and pixel closeness so flat white isn't confused with matching color bands
                diff_score = 1.0 - float(np.abs(va - vb).mean() / 255.0)
                va_c = va - va.mean()
                vb_c = vb - vb.mean()
                denom = float(np.linalg.norm(va_c) * np.linalg.norm(vb_c))
                pearson = float(np.dot(va_c, vb_c) / denom) if denom > 1e-3 else diff_score
                combined = max(pearson, diff_score if diff_score > 0.90 else 0.0)
                if combined >= corr_min and diff_score >= 0.80:
                    pairs.append((p, p + 1))
            p += 2
    finally:
        doc.close()
    return pairs


def join_cross_gutter_pairs_to_pdf(src_pdf: Path, dst_pdf: Path, pairs: list[tuple[int, int]]) -> int:
    """Losslessly join flagged facing pairs (p, p+1) into double-width spread pages."""
    pair_map = {a: b for a, b in pairs}
    skip = {b for _, b in pairs}
    src = fitz.open(str(src_pdf))
    out = fitz.open()
    try:
        for pno in range(src.page_count):
            if pno in skip:
                continue
            if pno in pair_map:
                p2 = pair_map[pno]
                r1 = src[pno].rect
                r2 = src[p2].rect
                h = max(r1.height, r2.height)
                np_page = out.new_page(width=r1.width + r2.width, height=h)
                np_page.show_pdf_page(fitz.Rect(0, 0, r1.width, r1.height), src, pno)
                np_page.show_pdf_page(fitz.Rect(r1.width, 0, r1.width + r2.width, r2.height), src, p2)
            else:
                r = src[pno].rect
                np_page = out.new_page(width=r.width, height=r.height)
                np_page.show_pdf_page(np_page.rect, src, pno)
        tmp = dst_pdf.with_name(dst_pdf.name + ".join.tmp")
        out.save(str(tmp), garbage=3, deflate=True)
        os.replace(tmp, dst_pdf)
        return out.page_count
    finally:
        out.close()
        src.close()


def split_rgb_overprint_channels(bgr_img: np.ndarray) -> dict[str, np.ndarray]:
    """Split Carnovsky-style 3-layer RGB overprint artwork into 3 isolated high-contrast grayscale views.

    Physical optical filter physics:
      - Looking through a RED filter makes RED ink vanish (bright) and CYAN/BLUE+GREEN ink dark -> R channel.
      - Looking through a GREEN filter makes GREEN ink vanish and MAGENTA/RED+BLUE ink dark -> G channel.
      - Looking through a BLUE filter makes BLUE ink vanish and YELLOW/RED+GREEN ink dark -> B channel.
    """
    if bgr_img.ndim != 3 or bgr_img.shape[2] < 3:
        raise ValueError("Expected 3-channel BGR image")
    b_ch, g_ch, r_ch = cv2.split(bgr_img[:, :, :3])
    clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8))
    return {
        "red_filter": clahe.apply(r_ch),
        "green_filter": clahe.apply(g_ch),
        "blue_filter": clahe.apply(b_ch),
    }


def _wide_blank_fraction(ink_fraction: Any, threshold: float = 0.01, min_run: int = 6) -> float:
    """Fraction of trimmed text block covered by blank runs of length >= min_run."""
    non_blank = np.flatnonzero(ink_fraction > threshold)
    if non_blank.size == 0:
        return 0.0
    sub = ink_fraction[int(non_blank[0]): int(non_blank[-1]) + 1] <= threshold
    tot = 0
    run = 0
    for is_b in sub:
        if is_b:
            run += 1
        else:
            if run >= min_run:
                tot += run
            run = 0
    if run >= min_run:
        tot += run
    return float(tot) / max(1, int(sub.size))


def detect_spread_direction(
    src_doc: Any,
    spread_indices: list[int],
    *,
    override_direction: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Detect reading direction ('ltr' horizontal vs 'rtl' vertical 豎排) on 2-up scanned spreads."""
    if override_direction and override_direction.strip().lower() in ("ltr", "rtl"):
        ov = override_direction.strip().lower()
        return ov, [{"source": "override", "direction": ov}]

    n = len(spread_indices)
    if n <= 7:
        sample_idxs = list(spread_indices)
    else:
        fracs = (0.12, 0.25, 0.38, 0.50, 0.63, 0.76, 0.88)
        sample_idxs = sorted({spread_indices[min(n - 1, int(f * n))] for f in fracs})

    scores: list[dict[str, Any]] = []
    rtl_votes = 0
    ltr_votes = 0
    for pno in sample_idxs:
        page = src_doc[pno]
        pix = page.get_pixmap(dpi=100, colorspace=fitz.csGRAY)
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
        mid = pix.width // 2
        for side, half_img in (("L", img[:, :mid]), ("R", img[:, mid:])):
            hh, hw = half_img.shape
            my = max(1, int(hh * 0.08))
            mx = max(1, int(hw * 0.08))
            crop = half_img[my: max(my + 1, hh - my), mx: max(mx + 1, hw - mx)]
            _, bw = cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
            ink = (bw > 0).astype(np.float32)
            if float(ink.mean()) < 0.005:
                continue
            row_ink = ink.mean(axis=1)
            col_ink = ink.mean(axis=0)
            nz_r = np.flatnonzero(row_ink > 0.01)
            nz_c = np.flatnonzero(col_ink > 0.01)
            r_std = float(row_ink[int(nz_r[0]): int(nz_r[-1]) + 1].std()) if nz_r.size else 0.0
            c_std = float(col_ink[int(nz_c[0]): int(nz_c[-1]) + 1].std()) if nz_c.size else 0.0
            r_wide = _wide_blank_fraction(row_ink, threshold=0.01, min_run=6)
            c_wide = _wide_blank_fraction(col_ink, threshold=0.01, min_run=6)
            vote = "rtl" if (c_wide > 1.5 * r_wide and c_std > 1.2 * r_std) else "ltr"
            if vote == "rtl":
                rtl_votes += 1
            else:
                ltr_votes += 1
            scores.append({
                "page": f"{pno + 1}{side}",
                "r_wide": round(r_wide, 3),
                "c_wide": round(c_wide, 3),
                "c_r_std": round(c_std / max(1e-6, r_std), 2),
                "vote": vote,
            })

    return ("rtl" if rtl_votes > ltr_votes else "ltr"), scores


def has_full_page_image(page: Any, min_ratio: float = 0.70) -> bool:
    """True when one raster image covers most of the page, i.e. the page is a scan."""
    area = max(1.0, float(page.rect.width * page.rect.height))
    return any(
        max(0.0, bb[2] - bb[0]) * max(0.0, bb[3] - bb[1]) / area >= min_ratio
        for bb in (info.get("bbox") for info in page.get_image_info())
        if bb
    )


def find_spread_pages(src_doc: Any) -> list[int]:
    """Zero-based indices of 2-up spread pages (width > 1.2 * height).

    Born-digital landscape documents (slides, wide tables) have the same shape but text that runs across
    the centre line, so cutting them would break words. Scans are always treated as spreads: the hidden
    OCR layer of a scan often joins lines across the gutter and proves nothing.
    """
    wide = [p for p in range(src_doc.page_count) if src_doc[p].rect.width > 1.2 * src_doc[p].rect.height]
    digital: set[int] = set()
    crossing = 0
    for pno in wide:
        page = src_doc[pno]
        if len(page.get_text("text").strip()) < 30 or has_full_page_image(page):
            continue
        digital.add(pno)
        w = float(page.rect.width)
        crossing += any(
            ln["bbox"][0] < 0.47 * w and ln["bbox"][2] > 0.53 * w
            for blk in page.get_text("dict")["blocks"]
            for ln in blk.get("lines", [])
            if any(sp["text"].strip() for sp in ln["spans"])
        )
    if digital and crossing >= 0.2 * len(digital):
        return [p for p in wide if p not in digital]
    return wide


def presplit_2up_spreads(
    src_pdf: Path,
    dst_pdf: Path,
    *,
    override_direction: str | None = None,
) -> dict[str, Any]:
    """Deterministically split 2-up spread pages (see find_spread_pages) onto a separate copy dst_pdf."""
    src = fitz.open(str(src_pdf))
    try:
        orig_pages = len(src)
        spread_indices = find_spread_pages(src)
        if not spread_indices:
            return {
                "split_performed": False,
                "orig_pages": orig_pages,
                "spread_pages": 0,
                "new_pages": orig_pages,
                "direction": None,
                "scores": [],
            }

        direction, scores = detect_spread_direction(
            src, spread_indices, override_direction=override_direction
        )
        spread_set = set(spread_indices)
        newdoc = fitz.open()
        try:
            for pno in range(orig_pages):
                page = src[pno]
                r = page.rect
                rot = page.rotation
                if pno in spread_set:
                    w, h = r.width, r.height
                    left_half = fitz.Rect(0.0, 0.0, w / 2.0, h)
                    right_half = fitz.Rect(w / 2.0, 0.0, w, h)
                    halves = (left_half, right_half) if direction == "ltr" else (right_half, left_half)
                    for half in halves:
                        np_page = newdoc.new_page(width=w / 2.0, height=h)
                        clip = (half * page.derotation_matrix) if rot else half
                        np_page.show_pdf_page(np_page.rect, src, pno, clip=clip)
                else:
                    np_page = newdoc.new_page(width=r.width, height=r.height)
                    np_page.show_pdf_page(np_page.rect, src, pno)
            new_pages = len(newdoc)
            dst_pdf.parent.mkdir(parents=True, exist_ok=True)
            tmp_pdf = dst_pdf.with_name(dst_pdf.name + ".split.tmp")
            newdoc.save(str(tmp_pdf), garbage=3, deflate=True)
        finally:
            newdoc.close()
    finally:
        src.close()

    os.replace(tmp_pdf, dst_pdf)
    return {
        "split_performed": True,
        "orig_pages": orig_pages,
        "spread_pages": len(spread_indices),
        "new_pages": new_pages,
        "direction": direction,
        "scores": scores,
        "output_pdf": str(dst_pdf),
    }


if __name__ == "__main__":
    if len(sys.argv) > 1:
        import json

        print(json.dumps(triage_pdf(Path(sys.argv[1])), ensure_ascii=False, indent=2))
