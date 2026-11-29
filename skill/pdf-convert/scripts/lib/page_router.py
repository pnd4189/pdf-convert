"""Zero-LLM-cost per-page complexity router and homogeneous slice grouper.

Reads the per-page CV scaffold already emitted by `lib/cv_grounding.py`
(`tables`, `visual_blobs`, `text_source`, `blocks`, `lines`) and assigns each
page to `fast_vision` (clean single-column prose, currently Hydrogen Low) or
`heavy_vision` (tables, diagonal diagrams, stamps/logos, degraded scans,
multi-column layouts, or QA-escalated retries — currently Neon Medium).

Pure Python with zero OpenCV/PyMuPDF imports for instant startup & testability.
"""

from __future__ import annotations

from statistics import median
from typing import Any

ROLE_FAST = "fast_vision"
ROLE_HEAVY = "heavy_vision"

DEFAULT_FAST_SLICE_SIZE = 4
DEFAULT_HEAVY_SLICE_SIZE = 2
DIGITAL_FAST_DPI = 150
STANDARD_DPI = 250
MIN_OCR_CONFIDENCE = 0.80


def _has_merged_cells(table: dict[str, Any]) -> bool:
    for cell in table.get("cells") or []:
        if int(cell.get("rowspan", 1)) > 1 or int(cell.get("colspan", 1)) > 1:
            return True
    return False


def _is_multicolumn(blocks: list[dict[str, Any]]) -> bool:
    """Detect side-by-side non-marginalia text columns with substantial vertical overlap."""
    body: list[list[float]] = []
    for blk in blocks:
        hint = str(blk.get("type_hint") or "").lower()
        if hint == "marginalia":
            continue
        box = blk.get("box")
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        x0, y0, x1, y1 = (float(v) for v in box)
        if (x1 - x0) >= 0.12 and (y1 - y0) >= 0.04 and (x1 - x0) <= 0.62:
            body.append([x0, y0, x1, y1])

    for i in range(len(body)):
        a = body[i]
        ha = a[3] - a[1]
        for j in range(i + 1, len(body)):
            b = body[j]
            hb = b[3] - b[1]
            v_overlap = min(a[3], b[3]) - max(a[1], b[1])
            if v_overlap <= 0:
                continue
            overlap_ratio = v_overlap / max(1e-6, min(ha, hb))
            h_gap = max(b[0] - a[2], a[0] - b[2])
            if overlap_ratio >= 0.40 and h_gap >= 0.02:
                return True
    return False


def classify_page_scaffold(
    scaffold: dict[str, Any],
    *,
    force_heavy: bool = False,
    escalated: bool = False,
    min_ocr_conf: float = MIN_OCR_CONFIDENCE,
) -> dict[str, Any]:
    """Classify one page into `fast_vision` or `heavy_vision` using free CV signals."""
    page_id = int(scaffold.get("page_id", 0))
    reasons: list[str] = []

    if force_heavy:
        reasons.append("force_heavy")
    if escalated:
        reasons.append("qa_escalated")

    tables = scaffold.get("tables") or []
    if tables:
        reasons.append(f"tables:{len(tables)}")
        if any(t.get("has_diagonal_overlay") for t in tables):
            reasons.append("diagonal_overlay")
        if any(_has_merged_cells(t) for t in tables):
            reasons.append("merged_cells")
        if any(str(t.get("grid_type") or "") == "borderless" for t in tables):
            reasons.append("borderless_table")

    blobs = scaffold.get("visual_blobs") or []
    if blobs:
        reasons.append(f"visual_blobs:{len(blobs)}")

    text_source = str(scaffold.get("text_source") or "none").lower()
    if text_source in {"ink_projection_fallback", "none", ""}:
        reasons.append(f"degraded_scan:{text_source or 'none'}")
    elif text_source in {"rapidocr", "pdf_hybrid"}:
        confs = [
            float(ln["conf"])
            for ln in (scaffold.get("lines") or [])
            if isinstance(ln, dict) and ln.get("conf") is not None
        ]
        if confs and median(confs) < min_ocr_conf:
            reasons.append(f"low_ocr_conf:{median(confs):.2f}")

    blocks = scaffold.get("blocks") or []
    if _is_multicolumn(blocks):
        reasons.append("multi_column")

    if reasons:
        return {
            "page_id": page_id,
            "role": ROLE_HEAVY,
            "reasons": reasons,
            "is_digital_fast_path": False,
            "recommended_dpi": STANDARD_DPI,
        }

    is_digital = text_source == "pdf_native"
    return {
        "page_id": page_id,
        "role": ROLE_FAST,
        "reasons": ["clean_digital_prose" if is_digital else "clean_single_column_text"],
        "is_digital_fast_path": is_digital,
        "recommended_dpi": DIGITAL_FAST_DPI if is_digital else STANDARD_DPI,
    }


def group_homogeneous_slices(
    page_routes: list[dict[str, Any]],
    *,
    fast_slice_size: int = DEFAULT_FAST_SLICE_SIZE,
    heavy_slice_size: int = DEFAULT_HEAVY_SLICE_SIZE,
) -> list[dict[str, Any]]:
    """Group ordered page routes into homogeneous slices (never mixing fast and heavy)."""
    if fast_slice_size < 1 or heavy_slice_size < 1:
        raise ValueError("slice sizes must be positive integers")
    slices: list[dict[str, Any]] = []
    current_pages: list[dict[str, Any]] = []
    current_role: str | None = None
    current_dpi: int | None = None

    def _flush() -> None:
        nonlocal current_pages, current_role, current_dpi
        if not current_pages or current_role is None:
            return
        pids = [int(p["page_id"]) for p in current_pages]
        slices.append({
            "role": current_role,
            "page_ids": pids,
            "source_pages": [pid + 1 for pid in pids],
            "recommended_dpi": current_dpi or STANDARD_DPI,
            "is_digital_fast_path": all(bool(p.get("is_digital_fast_path")) for p in current_pages),
            "reasons": sorted({r for p in current_pages for r in (p.get("reasons") or [])}),
        })
        current_pages = []
        current_role = None
        current_dpi = None

    for route in page_routes:
        role = str(route["role"])
        dpi = int(route.get("recommended_dpi") or STANDARD_DPI)
        cap = fast_slice_size if role == ROLE_FAST else heavy_slice_size
        if current_role is not None and (role != current_role or dpi != current_dpi or len(current_pages) >= cap):
            _flush()
        current_role = role
        current_dpi = dpi
        current_pages.append(route)
    _flush()
    return slices
