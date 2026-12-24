"""Pure-Python ADE grounding contract, HTML table-cell binder, and LandingAI v2 export.

Zero OpenCV/NumPy dependencies so QA and merge stages never silently degrade
when image-processing libraries are absent.
"""

from __future__ import annotations

from html.parser import HTMLParser
import json
import math
import os
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

# Strict single-number token (decimal or scientific notation) for normalized coords.
_FLOAT_TOKEN_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")

# LandingAI v1 supports BOTH suffix (`<:: desc : type ::>`) and prefix (`<::type: desc::>`) forms.
_ONTOLOGY_TYPES = r"(?:figure|diagram|logo|scan_code|attestation|marginalia|card)"
ONTOLOGY_SUFFIX_RE = re.compile(
    rf"<::\s*(.*?)\s*:\s*({_ONTOLOGY_TYPES})\s*::>",
    re.IGNORECASE | re.DOTALL,
)
ONTOLOGY_PREFIX_RE = re.compile(
    rf"<::\s*({_ONTOLOGY_TYPES})\s*:\s*(.*?)\s*::>",
    re.IGNORECASE | re.DOTALL,
)

# Combined regex for scanning every ontology block in order across a document.
ONTOLOGY_ANY_RE = re.compile(
    rf"<::\s*(?:(?P<ptype>{_ONTOLOGY_TYPES})\s*:\s*(?P<pbody>.*?)|(?P<sbody>.*?)\s*:\s*(?P<stype>{_ONTOLOGY_TYPES}))\s*::>",
    re.IGNORECASE | re.DOTALL,
)

_V2_TYPE_MAP = {
    "chunkTable": "table",
    "chunkFigure": "figure",
    "chunkDiagram": "figure",
    "chunkMarginalia": "marginalia",
    "chunkLogo": "logo",
    "chunkAttestation": "attestation",
    "chunkScanCode": "scan_code",
    "chunkCard": "card",
    "chunkHeading": "text",
    "chunkText": "text",
}

_FIGURE_SUBTYPE_PREFIX_RE = re.compile(
    r"^\s*(?:\[(ILLUSTRATION|CHART|PHOTOGRAPH|DIAGRAM)\]|type\s*=\s*(ILLUSTRATION|CHART|PHOTOGRAPH|DIAGRAM)\s*[:\-]?)\s*",
    re.IGNORECASE,
)
_ILLUSTRATION_HINT_RE = re.compile(
    r"\b(?:illustration|portrait|woodcut|drawing|painting|sketch|engraving|cartoon|artwork|"
    r"minh\s*họa|chân\s*dung|tranh\s*vẽ|hình\s*vẽ\s*nhân\s*vật)\b",
    re.IGNORECASE,
)
_PHOTO_HINT_RE = re.compile(
    r"\b(?:photograph|photo\s+of|real\s+photo|ảnh\s*chụp|bức\s*ảnh)\b",
    re.IGNORECASE,
)
_CHART_HINT_RE = re.compile(
    r"\b(?:bar\s*chart|line\s*chart|pie\s*chart|scatter\s*plot|histogram|graph\s+showing|biểu\s*đồ)\b",
    re.IGNORECASE,
)

MAX_TABLE_SPAN = 200

THOUGHT_LEAK_RE = re.compile(
    r"(?:"
    r"(?:^|\n|\.\d+|\.[a-zà-ỹ]{1,4}-)\s*>?\s*thought\b"
    r"|thought\s*\n\s*(?:Okay\b|The\s+(?:text|image|page)\b|I\s+(?:can|see|have|need|will)\b|Let(?:'s|\s+me)\b|Excellent\b|Wait,|Here\s+is\b|First,|Page\s+\d)"
    r"|CRITICAL\s+INSTRUCTION\s+\d+"
    r"|I\s+have\s+received\s+the\s+image\.?\s+Now\s+I\s+need"
    r"|I\s+(?:can\s+)?see\s+the\s+image\s+now\b"
    r"|Let'?s\s+analyze\s+the\s+image\s+(?:carefully|first|and\s+extract)"
    r"|Let(?:'s|\s+me)\s+(?:carefully\s+)?(?:transcribe|extract\s+the\s+text|construct\s+the\s+ADE|do\s+OCR\s+on\s+the\s+image|review\s+the\s+image\s+text)"
    r"|output\s+ONLY\s+the\s+ADE\s+Markdown"
    r"|into\s+(?:visually\s+grounded\s+)?(?:ADE\s+)?(?:markdown|format|anchor)\s+(?:as\s+specified|with\s+(?:anchors|bounding\s+boxes))"
    r"|OCR\s+engine\s+mode\s+on"
    r"|Wait,\s+the\s+image\s+is\b"
    r"|<rect\b[^>]*\b(?:x|y|width|height)\s*="
    r"|<text\b[^>]*\bx\s*=\s*['\"]?\d+"
    r"|extracting\s+visually\s+grounded\s+markdown"
    r"|Here\s+is\s+the\s+(?:verbatim|visually\s+grounded|extracted)\s+(?:ADE\s+)?markdown"
    r")",
    re.IGNORECASE,
)

_VALID_VISION_SOURCE_COMMENT_RE = re.compile(
    r"<!--\s*VISION_SOURCE\s*:\s*[^>]*-->",
    re.IGNORECASE,
)


def has_leaked_vision_source(text: str) -> bool:
    """Return True if bare VISION_SOURCE text remains outside valid HTML comments."""
    if not text or "vision_source" not in text.lower():
        return False
    return "vision_source" in _VALID_VISION_SOURCE_COMMENT_RE.sub("", text).lower()

WATERMARK_URL_LINE_RE = re.compile(
    r"(?:https?://|www\.|\b[a-z0-9-]+\.(?:com|net|org|vn|info|edu)\b)",
    re.IGNORECASE,
)

# Repeated Table-of-Contents dot/dash leader runs that vanish when converted to HTML tables.
LEADER_PUNCT_RE = re.compile(r"[\.\·…_\-=—–]{3,}")
# Decorative repeated ASCII border runs (e.g. `TTTTTTTTTTTTTTTT`) in legacy PDF text layers.
REPEATED_CHAR_RUN_RE = re.compile(r"(.)\1{7,}")
WATERMARK_BANNER_RE = re.compile(
    r"(?:tài\s+liệu\s+miễn\s+phí\s+cung\s+cấp\s+cho\s+cộng\s+đồng[^\n]*|"
    r"khosachquy\.com|metaisach\.com|tuvilyso\.org|vietlyso\.com|xuangiao\.com|sachdongyduoc)",
    re.IGNORECASE,
)
PDF_MOJIBAKE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u0900-\u0fff]")
PDF_TCVN3_MOJIBAKE_RE = re.compile(r"[®¸¹ª«¬µ¶·º»¼½¾]")
# VNI-Windows legacy 2-byte vowel+diacritic pairs (e.g. `SOÅ TÖÛ VI`, `TÖÔÙNG PHAÙP`).
# Excludes `[aAeEoO][áàãÁÀÃ]` so valid Unicode Vietnamese (`đoán`, `hoàn`, `loãng`) never matches.
PDF_VNI_MOJIBAKE_RE = re.compile(
    r"(?:[aAeEiIoOuUyYöÖ][ùøûõïÙØÛÕÏåÅäÄëË]|[öÖ][ôÔùøûõïÙØÛÕÏ])"
)


def is_corrupt_pdf_text_layer(text: str) -> tuple[bool, bool]:
    """Return (is_ctrl_or_glyph_mojibake, is_legacy_tcvn3_or_vni) for embedded PDF text."""
    if not text:
        return False, False
    n = len(text)
    is_ctrl = len(PDF_MOJIBAKE_CTRL_RE.findall(text)) > max(3, int(n * 0.01))
    is_tcvn = len(PDF_TCVN3_MOJIBAKE_RE.findall(text)) > max(8, int(n * 0.02))
    is_vni = len(PDF_VNI_MOJIBAKE_RE.findall(text)) > max(6, int(n * 0.015))
    return is_ctrl, (is_tcvn or is_vni)


_HTML_COMMENT_STRIP_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_ONTOLOGY_STRIP_RE = re.compile(r"<::[\s\S]*?::>")
_LEGACY_UNCLOSED_ONTOLOGY_STRIP_RE = re.compile(r"<::[\s\S]*?::(?!>)")
_FIGURE_TAG_STRIP_RE = re.compile(r"<figure\b[^>]*>[\s\S]*?</figure>", re.IGNORECASE)
_HTML_TAG_STRIP_RE = re.compile(
    r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[a-zA-Z_:][a-zA-Z0-9_.:-]*(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?)*\s*/?>"
    r"|<!DOCTYPE\b[^>]*>",
    re.IGNORECASE,
)
_MD_NOISE_STRIP_RE = re.compile(r"[#*_`~>|—–\-\s]+")


def extract_visible_body_chars(content: str) -> int:
    """Count visible non-whitespace body/table characters, ignoring anchors, comments, leaders, and ontology tags."""
    if not content:
        return 0
    cleaned = _HTML_COMMENT_STRIP_RE.sub("", content)
    cleaned = _ONTOLOGY_STRIP_RE.sub("", cleaned)
    cleaned = _LEGACY_UNCLOSED_ONTOLOGY_STRIP_RE.sub("", cleaned)
    cleaned = _FIGURE_TAG_STRIP_RE.sub("", cleaned)
    cleaned = _HTML_TAG_STRIP_RE.sub("", cleaned)
    cleaned = LEADER_PUNCT_RE.sub("", cleaned)
    cleaned = REPEATED_CHAR_RUN_RE.sub("", cleaned)
    cleaned = _MD_NOISE_STRIP_RE.sub("", cleaned)
    return len(cleaned)


def round_box(box: list[float], digits: int = 5) -> list[float]:
    return [round(max(0.0, min(1.0, float(v))), digits) for v in box]


def box_iou(a: list[float], b: list[float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def parse_normalized_box(box_str: str | None) -> list[float] | None:
    """Parse and strictly validate '[left, top, right, bottom]' in [0.0, 1.0].

    Shared identically by QA and merge so accepted QA boxes are never silently
    dropped to null during merge.
    """
    if not box_str or not isinstance(box_str, str):
        return None
    body = box_str.strip()
    if not (body.startswith("[") and body.endswith("]")):
        return None
    parts = [part.strip() for part in body[1:-1].split(",")]
    if len(parts) != 4:
        return None
    coords: list[float] = []
    for part in parts:
        if not _FLOAT_TOKEN_RE.fullmatch(part):
            return None
        try:
            value = float(part)
        except ValueError:
            return None
        if not math.isfinite(value) or not (0.0 <= value <= 1.0):
            return None
        coords.append(value)
    left, top, right, bottom = coords
    if (right - left) < 0.002 or (bottom - top) < 0.002:
        return None
    return coords


def box_list_to_dict(bbox: list[float] | None) -> dict[str, float] | None:
    if not bbox or len(bbox) != 4:
        return None
    return {"left": bbox[0], "top": bbox[1], "right": bbox[2], "bottom": bbox[3]}


def iter_ontology_blocks(text: str) -> list[tuple[str, str]]:
    """Return all (entity_type_lower, body_text) pairs from suffix or prefix `<:: ... ::>` blocks."""
    results: list[tuple[str, str]] = []
    for match in ONTOLOGY_ANY_RE.finditer(text):
        # Prefer suffix form when both could match (e.g. `<:: logo: Foo : logo ::>`)
        raw = match.group(0)
        s_match = ONTOLOGY_SUFFIX_RE.fullmatch(raw)
        if s_match:
            results.append((s_match.group(2).lower(), s_match.group(1).strip()))
        else:
            p_match = ONTOLOGY_PREFIX_RE.fullmatch(raw)
            if p_match:
                results.append((p_match.group(1).lower(), p_match.group(2).strip()))
    return results


def parse_ontology_block(text: str) -> tuple[str, str] | None:
    """Return the first (entity_type_lower, body_text) match in text, or None."""
    blocks = iter_ontology_blocks(text)
    return blocks[0] if blocks else None


def _infer_figure_subtype(desc: str) -> tuple[str, str]:
    """Extract optional explicit figure subtype or infer ILLUSTRATION/CHART/PHOTOGRAPH/DIAGRAM."""
    prefix = _FIGURE_SUBTYPE_PREFIX_RE.match(desc)
    if prefix:
        subtype = (prefix.group(1) or prefix.group(2) or "DIAGRAM").upper()
        cleaned = desc[prefix.end():].strip()
        return subtype, cleaned or desc
    if _PHOTO_HINT_RE.search(desc):
        return "PHOTOGRAPH", desc
    if _CHART_HINT_RE.search(desc):
        return "CHART", desc
    if _ILLUSTRATION_HINT_RE.search(desc):
        return "ILLUSTRATION", desc
    return "DIAGRAM", desc


class _TableGridParser(HTMLParser):
    """Parse the outermost HTML <table> into exact (row, col, rowspan, colspan) cell records."""

    def __init__(self) -> None:
        super().__init__()
        self.table_id: str | None = None
        self.cells: list[dict[str, Any]] = []
        self._occupied: set[tuple[int, int]] = set()
        self._table_depth = 0
        self._row = -1
        self._col = 0
        self._in_cell = False
        self._current_cell: dict[str, Any] | None = None
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if low == "table":
            self._table_depth += 1
            if self._table_depth == 1 and self.table_id is None:
                self.table_id = attr_map.get("id") or None
            return
        if self._table_depth != 1:
            return
        if low == "tr":
            self._row += 1
            self._col = 0
        elif low in ("td", "th"):
            if self._row < 0:
                self._row = 0
            while (self._row, self._col) in self._occupied:
                self._col += 1
            try:
                rowspan = max(1, min(MAX_TABLE_SPAN, int(attr_map.get("rowspan") or 1)))
            except ValueError:
                rowspan = 1
            try:
                colspan = max(1, min(MAX_TABLE_SPAN, int(attr_map.get("colspan") or 1)))
            except ValueError:
                colspan = 1
            for dr in range(rowspan):
                for dc in range(colspan):
                    self._occupied.add((self._row + dr, self._col + dc))
            self._current_cell = {
                "id": attr_map.get("id") or None,
                "row": self._row,
                "col": self._col,
                "rowspan": rowspan,
                "colspan": colspan,
                "text": "",
            }
            self._text_parts = []
            self._in_cell = True
            self._col += colspan
        elif low == "br" and self._in_cell:
            self._text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "table":
            if self._table_depth > 0:
                self._table_depth -= 1
            return
        if self._table_depth != 1:
            return
        if low in ("td", "th") and self._in_cell and self._current_cell is not None:
            self._current_cell["text"] = "".join(self._text_parts).strip()
            self.cells.append(self._current_cell)
            self._current_cell = None
            self._in_cell = False

    @property
    def n_rows(self) -> int:
        return max((r for r, _ in self._occupied), default=-1) + 1

    @property
    def n_cols(self) -> int:
        return max((c for _, c in self._occupied), default=-1) + 1


def _norm_tokens(text: str) -> set[str]:
    norm = unicodedata.normalize("NFC", text)
    cleaned = re.sub(r"[^\w]+", " ", norm.lower(), flags=re.UNICODE).strip()
    return {tok for tok in cleaned.split() if tok}


def _align_html_rows_to_lines(
    parser: _TableGridParser,
    table_box: list[float],
    scaffold_lines: list[dict[str, Any]],
) -> list[float] | None:
    """Monotonically align HTML table rows to CV text lines inside a borderless table.

    Returns exact normalized `row_edges` of length `parser.n_rows + 1`, or None
    when insufficient lines match cleanly.
    """
    n_rows = parser.n_rows
    if n_rows <= 0 or not scaffold_lines:
        return None
    tl, tt, tr, tb = table_box
    in_tbl = [
        ln for ln in scaffold_lines
        if (tl - 0.015 <= (ln["box"][0] + ln["box"][2]) / 2.0 <= tr + 0.015
            and tt - 0.010 <= (ln["box"][1] + ln["box"][3]) / 2.0 <= tb + 0.010)
    ]
    if not in_tbl:
        return None
    in_tbl.sort(key=lambda ln: ((ln["box"][1] + ln["box"][3]) / 2.0, ln["box"][0]))

    # Group CV lines into visual bands first.
    heights = sorted(ln["box"][3] - ln["box"][1] for ln in in_tbl)
    med_h = heights[len(heights) // 2] if heights else 0.015
    bands: list[dict[str, Any]] = []
    for ln in in_tbl:
        b = ln["box"]
        cy = (b[1] + b[3]) / 2.0
        if bands and abs(cy - bands[-1]["cy"]) <= max(0.008, med_h * 0.55):
            bands[-1]["lines"].append(ln)
            bands[-1]["y0"] = min(bands[-1]["y0"], b[1])
            bands[-1]["y1"] = max(bands[-1]["y1"], b[3])
            bands[-1]["cy"] = (bands[-1]["y0"] + bands[-1]["y1"]) / 2.0
        else:
            bands.append({"lines": [ln], "y0": b[1], "y1": b[3], "cy": cy})
    for band in bands:
        band["tokens"] = _norm_tokens(" ".join(ln.get("text", "") for ln in band["lines"]))

    # If visual band count matches HTML row count directly, use midpoints cleanly.
    if len(bands) == n_rows:
        edges = [tt]
        for i in range(n_rows - 1):
            edges.append(round((bands[i]["y1"] + bands[i + 1]["y0"]) / 2.0, 5))
        edges.append(tb)
        return edges if all(edges[i] < edges[i + 1] for i in range(n_rows)) else None

    # Otherwise greedily align HTML row tokens monotonically across bands (handles wrapped rows).
    row_texts: list[set[str]] = [set() for _ in range(n_rows)]
    for cell in parser.cells:
        if cell["rowspan"] == 1 and 0 <= cell["row"] < n_rows:
            row_texts[cell["row"]].update(_norm_tokens(cell["text"]))

    row_spans: list[tuple[float, float] | None] = [None] * n_rows
    b_idx = 0
    matched_count = 0
    for r in range(n_rows):
        if b_idx >= len(bands):
            break
        rtoks = row_texts[r]
        if not rtoks:
            continue
        # Search forward within a bounded lookahead window for the first strong band match
        lookahead = min(len(bands), b_idx + 4)
        best_j = -1
        best_score = 0.0
        for j in range(b_idx, lookahead):
            btoks = bands[j]["tokens"]
            if not btoks:
                continue
            overlap = len(rtoks & btoks) / max(1, min(len(rtoks), len(btoks)))
            if overlap > best_score:
                best_score = overlap
                best_j = j
        if best_j >= 0 and best_score >= 0.35:
            y0, y1 = bands[best_j]["y0"], bands[best_j]["y1"]
            next_b = best_j + 1
            # Consume immediate continuation band(s) if they overlap this row more than the next row
            next_rtoks = row_texts[r + 1] if r + 1 < n_rows else set()
            while next_b < len(bands):
                btoks = bands[next_b]["tokens"]
                cur_ov = len(rtoks & btoks) / max(1, len(btoks)) if btoks else 0.0
                nxt_ov = len(next_rtoks & btoks) / max(1, len(btoks)) if (btoks and next_rtoks) else 0.0
                if cur_ov >= 0.45 and cur_ov > nxt_ov:
                    y1 = max(y1, bands[next_b]["y1"])
                    next_b += 1
                else:
                    break
            row_spans[r] = (y0, y1)
            b_idx = next_b
            matched_count += 1

    if matched_count < max(2, int(n_rows * 0.5)):
        return None

    # Interpolate any unmatched rows between matched neighbors cleanly.
    edges = [tt] * (n_rows + 1)
    edges[-1] = tb
    # Fill known centers/boundaries first, then linearly interpolate gaps.
    known = [i for i, span in enumerate(row_spans) if span is not None]
    for k_pos, r in enumerate(known):
        y0, y1 = row_spans[r]  # type: ignore[misc]
        if k_pos == 0:
            if r == 0:
                edges[0] = min(tt, y0)
            else:
                step = (y0 - tt) / r
                for j in range(1, r + 1):
                    edges[j] = tt + step * j
        else:
            prev_r = known[k_pos - 1]
            _, prev_y1 = row_spans[prev_r]  # type: ignore[misc]
            gap_rows = r - prev_r
            if gap_rows == 1:
                edges[r] = (prev_y1 + y0) / 2.0
            else:
                step = (y0 - prev_y1) / gap_rows
                for j in range(1, gap_rows + 1):
                    edges[prev_r + j] = prev_y1 + step * j
        if k_pos == len(known) - 1:
            rem = n_rows - 1 - r
            if rem == 0:
                edges[n_rows] = max(tb, y1)
            else:
                step = (max(tb, y1) - y1) / rem
                for j in range(1, rem + 1):
                    edges[r + j] = y1 + step * j
    edges = [round(max(0.0, min(1.0, e)), 5) for e in edges]
    return edges if all(edges[i] < edges[i + 1] for i in range(n_rows)) else None


def _palace_edges(
    parser: "_TableGridParser", table_box: list[float] | None, resolved_box: list[float] | None, png_path: str | Path | None
) -> tuple[list[float], list[float]] | None:
    """Drawn column and row rules of a twelve-palace chart, or None for other tables and unsure matches.

    Generic detection takes the arrows across the merged centre and notebook lines for rules, which moves cells
    into the neighbouring palace.
    """
    if png_path is None or not resolved_box:
        return None
    try:
        from .palace_grid import is_palace_layout, palace_grid_from_png
    except ImportError:
        return None
    if not is_palace_layout(parser.n_rows, parser.n_cols, parser.cells):
        return None
    grid = palace_grid_from_png(png_path, resolved_box, *([table_box] if table_box and table_box != resolved_box else []))
    if grid is None or grid["confidence"] < 0.85 or grid["weakest"] < 0.4:
        return None
    return grid["cols"], grid["rows"]


def bind_html_table_cells(
    table_html: str,
    table_box: list[float] | None,
    scaffold: dict[str, Any] | None,
    chunk_id: str,
    page_num: int,
    *,
    png_path: str | Path | None = None,
) -> tuple[list[float] | None, dict[str, dict[str, Any]]]:
    """Bind HTML <table> and every <td>/<th> cell to CV-exact boxes and grid positions."""
    parser = _TableGridParser()
    parser.feed(table_html)
    n_rows, n_cols = parser.n_rows, parser.n_cols

    # Choose best matching CV table from scaffold.
    # C4 fix: NEVER blindly bind a table with an explicit table_box to an unrelated
    # cv_table (IoU == 0.0). Only fall back to a sole CV table when table_box is None.
    cv_table: dict[str, Any] | None = None
    cv_tables = (scaffold or {}).get("tables", []) if isinstance(scaffold, dict) else []
    if cv_tables:
        if table_box is not None:
            scored = [(box_iou(table_box, t["box"]), t) for t in cv_tables]
            scored.sort(key=lambda item: item[0], reverse=True)
            if scored[0][0] >= 0.25:
                cv_table = scored[0][1]
        elif len(cv_tables) == 1:
            cv_table = cv_tables[0]

    # For ruled tables, OpenCV line boundaries are pixel-exact -> snap table_box to cv_table["box"].
    # For borderless tables, prefer an explicit VLM table_box unless CV aligns closely (>= 0.85 IoU)
    # so a looser heuristic band never overwrites a tight VLM financial-table box.
    if cv_table and (table_box is None or cv_table.get("grid_type", "ruled") == "ruled" or box_iou(table_box, cv_table["box"]) >= 0.85):
        resolved_table_box = list(cv_table["box"])
    else:
        resolved_table_box = list(table_box) if table_box else (list(cv_table["box"]) if cv_table else None)
    entries: dict[str, dict[str, Any]] = {}
    if parser.table_id:
        entries[parser.table_id] = {
            "page": page_num,
            "type": "table",
            "box": box_list_to_dict(resolved_table_box),
            "bbox": resolved_table_box,
        }

    # Index CV cells only when CV topology matches HTML dimensions (prevents C4 row/col overlap).
    cv_exact: dict[tuple[int, int, int, int], list[float]] = {}
    row_edges: list[float] = []
    col_edges: list[float] = []
    palace = _palace_edges(parser, table_box, resolved_table_box, png_path)
    if palace:
        col_edges, row_edges = palace
        resolved_table_box = [col_edges[0], row_edges[0], col_edges[-1], row_edges[-1]]
        if parser.table_id:
            entries[parser.table_id].update(box=box_list_to_dict(resolved_table_box), bbox=resolved_table_box)
    elif cv_table:
        raw_rows = list(cv_table.get("row_edges", []))
        raw_cols = list(cv_table.get("col_edges", []))
        rows_match = len(raw_rows) == n_rows + 1
        cols_match = len(raw_cols) == n_cols + 1
        if rows_match:
            row_edges = raw_rows
        if cols_match:
            col_edges = raw_cols
        if rows_match and cols_match:
            for cell in cv_table.get("cells", []):
                key = (cell["row"], cell["col"], cell["rowspan"], cell["colspan"])
                cv_exact[key] = list(cell["box"])

    # For borderless tables or wrapped rows where CV edges didn't match HTML dimensions,
    # try optional image ink-valley refinement (exact non-uniform columns & DP row boundaries),
    # then fall back to pure-Python monotonic text-line row alignment.
    if resolved_table_box and (not row_edges or not col_edges) and png_path is not None:
        try:
            from .cv_grounding import refine_table_edges_from_image

            row_weights = [1.0] * max(1, n_rows)
            for cell in parser.cells:
                if cell["rowspan"] == 1 and 0 <= cell["row"] < n_rows:
                    txt = cell["text"]
                    est = max(1, txt.count("\n") + 1, int(math.ceil(len(txt) / 42.0)) if (cell["col"] == 0 and n_cols >= 3) else 1)
                    row_weights[cell["row"]] = max(row_weights[cell["row"]], 1.0 + 0.65 * max(0, est - 1))
            if n_rows > 0:
                row_weights[0] = max(row_weights[0], 1.5)
            img_rows, img_cols = refine_table_edges_from_image(
                png_path, resolved_table_box, n_rows, n_cols, row_weights=row_weights
            )
            if not col_edges and img_cols and len(img_cols) == n_cols + 1:
                col_edges = img_cols
            if not row_edges and img_rows and len(img_rows) == n_rows + 1:
                row_edges = img_rows
        except Exception:
            pass

    if not row_edges and resolved_table_box and isinstance(scaffold, dict):
        aligned_rows = _align_html_rows_to_lines(parser, resolved_table_box, scaffold.get("lines", []))
        if aligned_rows is not None:
            row_edges = aligned_rows

    # Build consistent axis edges so every cell in the table uses one coherent coordinate system.
    if resolved_table_box and n_rows > 0 and n_cols > 0:
        tl, tt, tr, tb = resolved_table_box
        tw, th = tr - tl, tb - tt
        if len(row_edges) != n_rows + 1:
            row_edges = [round(tt + th * (i / n_rows), 5) for i in range(n_rows + 1)]
        if len(col_edges) != n_cols + 1:
            col_edges = [round(tl + tw * (i / n_cols), 5) for i in range(n_cols + 1)]

    for cell in parser.cells:
        cid = cell.get("id")
        if not cid:
            continue
        r, c, rs, cs = cell["row"], cell["col"], cell["rowspan"], cell["colspan"]
        cell_box: list[float] | None = None
        if (r, c, rs, cs) in cv_exact:
            cell_box = cv_exact[(r, c, rs, cs)]
        elif row_edges and col_edges and (r + rs) < len(row_edges) and (c + cs) < len(col_edges):
            cell_box = round_box([col_edges[c], row_edges[r], col_edges[c + cs], row_edges[r + rs]])

        entries[cid] = {
            "page": page_num,
            "type": "tableCell",
            "box": box_list_to_dict(cell_box),
            "bbox": cell_box,
            "position": {
                "row": r,
                "col": c,
                "rowspan": rs,
                "colspan": cs,
                "chunk_id": chunk_id,
            },
        }
    return resolved_table_box, entries


def bind_chunk_lines_and_snap(
    chunk_content: str,
    chunk_box: list[float] | None,
    chunk_type: str,
    scaffold: dict[str, Any] | None,
) -> tuple[list[float] | None, list[dict[str, Any]]]:
    """Attach line-level atomic_grounding and conservatively snap drifted text boxes to CV lines."""
    if not scaffold or not chunk_box or chunk_type not in {"chunkText", "chunkHeading", "chunkMarginalia"}:
        return chunk_box, []
    lines = scaffold.get("lines", [])
    if not lines:
        return chunk_box, []

    h_tol = 0.015
    v_tol = 0.004
    matched: list[dict[str, Any]] = []
    for ln in lines:
        lb = ln["box"]
        cx = (lb[0] + lb[2]) / 2.0
        cy = (lb[1] + lb[3]) / 2.0
        if (chunk_box[0] - h_tol <= cx <= chunk_box[2] + h_tol
                and chunk_box[1] - v_tol <= cy <= chunk_box[3] + v_tol):
            matched.append(ln)
    if not matched:
        return chunk_box, []

    matched.sort(key=lambda ln: (ln["box"][1], ln["box"][0]))
    union_box = round_box([
        min(ln["box"][0] for ln in matched) - 0.003,
        min(ln["box"][1] for ln in matched) - 0.003,
        max(ln["box"][2] for ln in matched) + 0.003,
        max(ln["box"][3] for ln in matched) + 0.003,
    ])
    snapped = union_box if box_iou(chunk_box, union_box) >= 0.45 else chunk_box

    # Compute ranges against visible text (stripping ontology wrapper for marginalia
    # so v2 export ranges never exceed len(rendered)).
    effective_text = chunk_content
    if chunk_type == "chunkMarginalia":
        parsed = parse_ontology_block(chunk_content)
        if parsed:
            effective_text = parsed[1]

    atomic: list[dict[str, Any]] = []
    content_len = len(effective_text)
    total_hint = sum(max(1, len(ln.get("text", ""))) for ln in matched)
    cursor = 0
    for idx, ln in enumerate(matched):
        lb = ln["box"]
        share = max(1, len(ln.get("text", ""))) / total_hint
        end = content_len if idx == len(matched) - 1 else min(content_len, cursor + max(1, int(round(content_len * share))))
        if end < cursor:
            end = cursor
        atomic.append({
            "box": {"xmin": lb[0], "ymin": lb[1], "xmax": lb[2], "ymax": lb[3]},
            "range": {"start": cursor, "end": end},
        })
        cursor = end
    return snapped, atomic


def build_landingai_v2_export(v1_payload: dict[str, Any]) -> dict[str, Any]:
    """Convert an ADE v1 JSON payload into LandingAI ADE Gen2 (`dpt-3`) hierarchical `structure` JSON.

    Strictly follows LandingAI ADE OpenAPI v1.1.0:
    - `Document` omits `id`.
    - `Page` omits `id` (only spreadsheet `sheet` nodes carry `id`).
    - `table` elements omit `atomic_grounding` (only leaf nodes carry it).
    - `chunkScanCode` maps to `"scan_code"`.
    - Missing boxes serialize as `null`, never fabricated `[0, 0, 1, 1]`.
    - `page_start` excludes the inter-page separator so page >= 2 offsets are exact.
    """
    grounding = v1_payload.get("grounding", {})
    chunks = v1_payload.get("chunk_level", [])
    meta = v1_payload.get("metadata", {})
    total_pages = int(meta.get("total_pages", 0))

    chunks_by_page: dict[int, list[dict[str, Any]]] = {}
    for split in v1_payload.get("split_level", []):
        chunks_by_page.setdefault(int(split.get("page_number", 0)), [])
    for chunk in chunks:
        chunks_by_page.setdefault(int(chunk.get("page_number", 0)), []).append(chunk)
    ordered_page_ids = sorted(chunks_by_page) if chunks_by_page else list(range(total_pages))

    cells_by_chunk: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for gid, entry in grounding.items():
        if entry.get("type") == "tableCell" and isinstance(entry.get("position"), dict):
            cid = str(entry["position"].get("chunk_id", ""))
            cells_by_chunk.setdefault(cid, []).append((gid, entry))

    markdown_parts: list[str] = []
    cursor = 0
    page_nodes: list[dict[str, Any]] = []
    type_counters: dict[str, int] = {}

    def next_id(kind: str) -> str:
        idx = type_counters.get(kind, 0)
        type_counters[kind] = idx + 1
        return f"{kind}-{idx}"

    def to_xy_box(bbox: list[float] | None) -> dict[str, float] | None:
        if not bbox or len(bbox) != 4:
            return None
        return {"xmin": bbox[0], "ymin": bbox[1], "xmax": bbox[2], "ymax": bbox[3]}

    for page_id in ordered_page_ids:
        page_children: list[dict[str, Any]] = []
        page_chunks = chunks_by_page.get(page_id, [])
        page_start: int | None = None
        for chunk in page_chunks:
            cid = chunk["chunk_id"]
            ctype = chunk.get("type", "chunkText")
            content = str(chunk.get("content", "")).strip()
            g_entry = grounding.get(cid, {})
            bbox = g_entry.get("bbox")
            if markdown_parts:
                sep = "\n\n"
                markdown_parts.append(sep)
                cursor += len(sep)

            start = cursor
            if page_start is None:
                page_start = start

            block_kind = _V2_TYPE_MAP.get(ctype, "text")
            if block_kind == "table":
                rendered = content
            elif block_kind == "figure":
                parsed = parse_ontology_block(content)
                raw_desc = parsed[1] if parsed else content
                fig_type, desc = _infer_figure_subtype(raw_desc)
                rendered = f'<figure type="{fig_type}">\n<description>{desc}</description>\n</figure>'
            elif block_kind in {"marginalia", "logo", "attestation", "scan_code", "card"}:
                parsed = parse_ontology_block(content)
                rendered = parsed[1] if parsed else content
            else:
                rendered = content

            markdown_parts.append(rendered)
            cursor += len(rendered)
            end = cursor

            node: dict[str, Any] = {
                "id": next_id(block_kind),
                "type": block_kind,
                "grounding": {
                    "page": page_id + 1,
                    "box": to_xy_box(bbox),
                    "range": {"start": start, "end": end},
                },
            }

            if block_kind == "table":
                cell_children = []
                cell_list = cells_by_chunk.get(cid, [])
                cell_list.sort(key=lambda pair: (pair[1]["position"]["row"], pair[1]["position"]["col"]))
                for gid, cell_entry in cell_list:
                    pos = cell_entry["position"]
                    c_start, c_end = start, end
                    tag_pat = re.search(
                        rf"""<t[dh][^>]*\s+id\s*=\s*['"]{re.escape(gid)}['"][^>]*>(.*?)</t[dh]>""",
                        rendered,
                        re.IGNORECASE | re.DOTALL,
                    )
                    if tag_pat:
                        c_start = start + tag_pat.start(1)
                        c_end = start + tag_pat.end(1)
                    cell_children.append({
                        "id": next_id("table_cell"),
                        "type": "table_cell",
                        "row": pos["row"],
                        "col": pos["col"],
                        "rowspan": pos["rowspan"],
                        "colspan": pos["colspan"],
                        "grounding": {
                            "page": page_id + 1,
                            "box": to_xy_box(cell_entry.get("bbox")),
                            "range": {"start": c_start, "end": c_end},
                        },
                        "atomic_grounding": [],
                    })
                node["children"] = cell_children
            else:
                atomic = []
                r_len = len(rendered)
                raw_atomic = g_entry.get("atomic_grounding", []) or []
                max_raw_end = max((int((item.get("range") or {}).get("end", 0)) for item in raw_atomic), default=0)
                scale = (r_len / max_raw_end) if (max_raw_end > r_len and max_raw_end > 0) else 1.0
                for item in raw_atomic:
                    rng = item.get("range", {})
                    rel_s = int(round(int(rng.get("start", 0)) * scale))
                    rel_e = int(round(int(rng.get("end", r_len)) * scale))
                    a_start = max(start, min(end, start + rel_s))
                    a_end = max(a_start, min(end, start + rel_e))
                    if a_end <= a_start:
                        continue
                    atomic.append({
                        "box": item["box"],
                        "page": page_id + 1,
                        "range": {"start": a_start, "end": a_end},
                    })
                node["atomic_grounding"] = atomic

            page_children.append(node)

        effective_page_start = page_start if page_start is not None else cursor
        page_nodes.append({
            "type": "page",
            "status": "ok",
            "grounding": {
                "page": page_id + 1,
                "box": {"xmin": 0.0, "ymin": 0.0, "xmax": 1.0, "ymax": 1.0},
                "range": {"start": effective_page_start, "end": cursor},
            },
            "children": page_children,
        })

    full_md = "".join(markdown_parts)
    return {
        "markdown": full_md,
        "metadata": {
            "source": meta.get("source", "document.pdf"),
            "page_count": total_pages,
            "output_markdown_chars": len(full_md),
            "range_units": "unicode_codepoints",
            "schema_version": "ade_landing_ai_v2_structure",
            "total_chunks": meta.get("total_chunks", len(chunks)),
            "grounded_elements": meta.get("grounded_elements", len(grounding)),
        },
        "structure": {
            "type": "document",
            "children": page_nodes,
        },
    }


def write_scaffold_json(scaffold: dict[str, Any], path: Path) -> None:
    """Atomically persist a per-page CV scaffold with private permissions and fsync."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(scaffold, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
