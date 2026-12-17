#!/usr/bin/env python3
"""
step2.75_qa_sweep.py — Final QA Sweep (Landing.AI ADE Standard)

Checks:
  1. Anchor IDs + Normalized box coordinates (0.00-1.00) using shared ade_grounding parser
  2. Markdown table ban (must use HTML <table>)
  3. Cell-level Grounding (<table>, <td>, <th> must have unique page-prefixed id)
  4. Native vision provenance marker when a manifest is available
  5. Figure/diagram semantic description for pages with visual candidates / CV overlays / large visual blobs

Supports both bounded per-slice QA (`--slice-id` / `--pages` / slice manifests capped at 64 files)
and full-document QA (`<= 1,024` pages when backed by a job manifest).

Exit codes:
  0 = PASS
  1 = HARD critical (anchor / box / table / vision-provenance) — must repair
  2 = SOFT critical only (figure ontology / visual-keyword references)
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from lib.ade_grounding import (
    LEADER_PUNCT_RE,
    REPEATED_CHAR_RUN_RE,
    THOUGHT_LEAK_RE,
    WATERMARK_BANNER_RE,
    WATERMARK_URL_LINE_RE,
    extract_visible_body_chars,
    has_leaked_vision_source,
    iter_ontology_blocks,
    parse_normalized_box,
)
from lib.batch_policy import MAX_METADATA_PAGES

# Accept canonical numeric IDs (`0-1`) and structured page-scoped IDs (`0-t1-r0-c0`) without leading zero ordinals.
_PAGE_ID_PATTERN = r"(?:0|[1-9]\d*)-(?:0|[1-9]\d*|[a-z][a-z0-9_-]{0,31})"

ANCHOR_RE = re.compile(
    rf"""<a\s+id\s*=\s*['"]({_PAGE_ID_PATTERN})['"]\s*(?:box\s*=\s*['"]([^'"]+)['"])?\s*>\s*</a>""",
    re.IGNORECASE,
)
MALFORMED_ANCHOR_RE = re.compile(
    r"""<a\s+id\s*=\s*['"][^'"]*['"][^>]*>(?:\s*<a\s*/>|\s*(?!</a>))|<a\s+id\s*=\s*['"][^'"]*['"][^>]*/>""",
    re.IGNORECASE,
)


def _validate_box(box_str: str) -> bool:
    """Return True iff box_str passes the shared strict normalized-box parser."""
    return parse_normalized_box(box_str) is not None


MD_TABLE_RE = re.compile(r"\|[\s-]*-{3,}[\s-]*\|")
TABLE_HTML_RE = re.compile(r"<table(?=[\s/>])[^>]*>", re.IGNORECASE)
TABLE_ID_RE = re.compile(
    rf"""<table(?=[\s/>])[^>]*\s+id\s*=\s*['"]({_PAGE_ID_PATTERN})['"][^>]*>""",
    re.IGNORECASE,
)
# Lookahead ensures <thead>, <tbody>, <tfoot> are never counted as data cells.
TD_TAG_RE = re.compile(r"<t[dh](?=[\s/>])[^>]*>", re.IGNORECASE)
TD_WITH_ID_RE = re.compile(
    rf"""<t[dh](?=[\s/>])[^>]*\s+id\s*=\s*['"]({_PAGE_ID_PATTERN})['"][^>]*>""",
    re.IGNORECASE,
)
BLANK_PAGE_RE = re.compile(r"<!--\s*TRANG TRỐNG\s*-\s*ĐÃ XÁC MINH\s*-->")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
QA_WARNING_RE = re.compile(r"<!--\s*QA_WARNING\s*:", re.IGNORECASE)
VISION_SOURCE_RE = re.compile(r"<!--\s*VISION_SOURCE\s*:\s*[^>]+-->", re.IGNORECASE)

VISUAL_KEYWORD_RE = re.compile(
    r"(?:"
    r"(?:biểu\s*đồ|sơ\s*đồ|hình(?:\s*vẽ|\s*minh\s*họa)?|figure|fig\.?|diagram|chart)"
    r"\s*[:#]?\s*(?:\d+(?:[\.\-][\dA-Za-z]+)?|[A-Z](?:[\.\-][\dA-Za-z]+)?\b)"
    r"|"
    r"(?:xem|như|theo|coi|see|as\s+shown\s+in|as\s+per|refer\s+to)"
    r"\s+(?:bảng|hình|sơ\s*đồ|biểu\s*đồ|đồ\s*thị|figure|diagram|chart|grid)\b"
    r"|"
    r"(?:图|圖|表)\s*\d+"
    r"|"
    r"(?:hình|sơ\s*đồ|biểu\s*đồ|bảng)\s+(?:bên\s+)?(?:trên|dưới|trái|phải|này|sau|trước)"
    r")",
    re.IGNORECASE,
)
RELATION_DETAIL_RE = re.compile(
    r"("
    r"đường|nối|liên\s*kết|mũi\s*tên|vị\s*trí|bố\s*cục|quan\s*hệ|ô|hàng|cột|"
    r"vòng|cung|nút|điểm|trái|phải|trên|dưới|cạnh|bên|giữa|chứa|gồm|"
    r"|node|edge|connection|connector|dashed|solid|circle|circular|rectangle|"
    r"rectangular|square|triangle|polygon|grid|cell|column|row|"
    r"|arrow|points\s+(?:to|toward|rightward|leftward|upward|downward)|pointing|"
    r"above|below|left(?:\s+side)?|right(?:\s+side)?|top|bottom|inside|outside|"
    r"between|adjacent|opposite|center|centre|center(?:ed|er)?|"
    r"|labeled|labelled|labeled\s+as|positioned|aligned|arranged|"
    r"branches?|stem|leaf|leaves|tree|graph|chart|diagram|panel|quadrant|"
    r"|上|下|左|右|中心|中|外|内|連|連接|箭頭|向"
    r")",
    re.IGNORECASE,
)

CANONICAL_PAGE_RE = re.compile(r"^page_(0|[1-9]\d*)\.md$")
MAX_PAGE_MARKDOWN_BYTES = 8 * 1024 * 1024
MAX_SLICE_FILES = 64
VISION_SOURCE_DETAILS_RE = re.compile(
    r"<!--\s*VISION_SOURCE\s*:\s*(.*?)(?:\s+sha256=([0-9a-fA-F]{64}))?\s*-->", re.IGNORECASE
)


def page_num(fname: str) -> int:
    match = CANONICAL_PAGE_RE.fullmatch(fname)
    if not match:
        raise ValueError(f"non-canonical page filename: {fname}")
    return int(match.group(1))


def _parse_pages_filter(spec: str) -> set[int]:
    pages: set[int] = set()
    for token in spec.split(","):
        part = token.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
            if lo < 1 or hi < lo:
                raise ValueError(f"invalid --pages range: {part}")
            pages.update(range(lo, hi + 1))
        else:
            p = int(part)
            if p < 1:
                raise ValueError(f"invalid --pages entry: {part}")
            pages.add(p)
    if not pages:
        raise ValueError("empty --pages specification")
    return pages


def _load_manifest(path: str | None, md_dir: str) -> dict:
    candidates = [Path(path)] if path else [Path(md_dir).parent / "native_manifest.json"]
    for candidate in candidates:
        if not candidate.exists():
            if path:
                raise ValueError(f"QA manifest is missing: {candidate}")
            continue
        if candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_size > 64 * 1024 * 1024:
            raise ValueError(f"QA manifest is unsafe or exceeds its byte bound: {candidate}")
        try:
            return _load_bounded_json(candidate, 64 * 1024 * 1024, "QA manifest")
        except ValueError as exc:
            raise ValueError(f"cannot read QA manifest {candidate}: {exc}") from exc
    return {}


def _page_visual_candidates(manifest: dict) -> dict[int, list[dict]]:
    result: dict[int, list[dict]] = {}
    for item in manifest.get("visual_candidates", []) or []:
        page_no = item.get("page_no")
        if page_no is None:
            continue
        result.setdefault(int(page_no), []).append(item)
    return result


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_bounded_text(path: Path, limit: int) -> str:
    with path.open("rb") as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"file exceeds its {limit}-byte bound: {path}")
    return raw.decode("utf-8")


def _load_bounded_json(path: Path, limit: int, label: str) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"{label} is unsafe or exceeds its byte bound")
    try:
        value = json.loads(_read_bounded_text(path, limit))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} is invalid: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"{label} is not an object")
    return value


def _write_report_atomic(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as destination:
            json.dump(report, destination, ensure_ascii=False, indent=2)
            destination.flush()
            os.fsync(destination.fileno())
        os.replace(temporary_name, path)
        directory_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary_name).unlink(missing_ok=True)


def _build_render_index(manifest: dict, slice_record: dict | None = None) -> dict[int, dict]:
    """Load render_manifest.json at most ONCE and index by zero-based page_id (H1 fix)."""
    candidates = manifest.get("rendered_pages", []) or []
    render_manifest = (slice_record or {}).get("render_manifest") or manifest.get("render_manifest")
    if render_manifest:
        render_path = Path(str(render_manifest))
        try:
            value = _load_bounded_json(render_path, 8 * 1024 * 1024, "render manifest")
            candidates = value.get("rendered_pages", candidates) or candidates
        except ValueError:
            pass
    index: dict[int, dict] = {}
    for item in candidates:
        if isinstance(item, dict) and item.get("page_id") is not None:
            index[int(item["page_id"])] = item
    return index


def _safe_binding_error(content: str, expected: dict | None) -> str | None:
    """Require the exact render path/hash while the slice files still exist."""
    if expected is None:
        return "missing expected render manifest binding"
    marker = VISION_SOURCE_DETAILS_RE.search(content)
    if not marker:
        return "missing exact VISION_SOURCE render binding"
    expected_path = Path(str(expected.get("png_path", expected.get("png_name", ""))))
    actual_path = Path(marker.group(1).strip())
    expected_hash = str(expected.get("png_sha256", "")).lower()
    if not expected_path.is_absolute() or not actual_path.is_absolute():
        return "VISION_SOURCE paths must be absolute"
    if actual_path.resolve(strict=False) != expected_path.resolve(strict=False):
        return "VISION_SOURCE path does not match the active render"
    if marker.group(2) is None or marker.group(2).lower() != expected_hash:
        return "VISION_SOURCE hash does not match the active render"
    try:
        if not expected_path.is_file() or _sha256_file(expected_path) != expected_hash:
            return "active render file is missing or its hash changed"
    except OSError as error:
        return f"cannot verify active render: {error}"
    return None


def _issue(code: str, severity: str, detail: str) -> dict:
    return {"code": code, "severity": severity, "detail": detail[:240]}


def _analyze_scaffold_coverage(scaf_data: dict | None) -> dict:
    """Summarize reliable CV text, bottom-zone lines, ruled tables, and visual blobs in one pass."""
    stats = {
        "reliable_lines": 0,
        "reliable_chars": 0,
        "bottom_lines": 0,
        "bottom_chars": 0,
        "ink_bands": 0,
        "dark_ratio": 0.0,
        "ruled_multi_cell_tables": 0,
        "has_diagonal_overlay": False,
        "large_blobs": 0,
    }
    if not isinstance(scaf_data, dict):
        return stats

    try:
        stats["dark_ratio"] = float(scaf_data.get("dark_ratio") or 0.0)
    except (TypeError, ValueError):
        stats["dark_ratio"] = 0.0
    text_source = str(scaf_data.get("text_source") or "none")
    raw_lines = scaf_data.get("lines") or []
    if text_source == "ink_projection_fallback":
        stats["ink_bands"] = len(raw_lines)
    else:
        for ln in raw_lines:
            if not isinstance(ln, dict):
                continue
            txt = unicodedata.normalize("NFC", str(ln.get("text") or ""))
            if WATERMARK_URL_LINE_RE.search(txt) or WATERMARK_BANNER_RE.search(txt):
                continue
            n_chars = len(re.sub(r"\s+", "", REPEATED_CHAR_RUN_RE.sub("", LEADER_PUNCT_RE.sub("", txt))))
            if text_source in {"pdf_native", "pdf_hybrid"}:
                is_reliable = n_chars >= 2
            else:
                try:
                    conf = float(ln.get("conf", 1.0))
                except (TypeError, ValueError):
                    conf = 0.0
                is_reliable = conf >= 0.78 and n_chars >= 4
            if not is_reliable:
                continue
            stats["reliable_lines"] += 1
            stats["reliable_chars"] += n_chars
            box = ln.get("box")
            if isinstance(box, list) and len(box) == 4:
                try:
                    top_y, bot_y = float(box[1]), float(box[3])
                    if top_y >= 0.72 and bot_y <= 0.93:
                        stats["bottom_lines"] += 1
                        stats["bottom_chars"] += n_chars
                except (TypeError, ValueError):
                    pass

    for tbl in scaf_data.get("tables") or []:
        if not isinstance(tbl, dict):
            continue
        grid_type = str(tbl.get("grid_type") or "ruled")
        rows = int(tbl.get("rows") or max(0, len(tbl.get("row_edges") or []) - 1))
        cols = int(tbl.get("cols") or max(0, len(tbl.get("col_edges") or []) - 1))
        cells = tbl.get("cells") or []
        if grid_type == "ruled" and rows >= 2 and cols >= 2 and len(cells) >= 6:
            stats["ruled_multi_cell_tables"] += 1
            if tbl.get("has_diagonal_overlay"):
                stats["has_diagonal_overlay"] = True

    scaf_w = float(scaf_data.get("width") or 0.0)
    scaf_h = float(scaf_data.get("height") or 0.0)
    for blob in scaf_data.get("visual_blobs") or []:
        if not isinstance(blob, dict):
            continue
        bb = blob.get("box")
        if isinstance(bb, list) and len(bb) == 4:
            try:
                x0, y0, x1, y1 = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
                # Ignore narrow scan-binding shadows or edge border strips hugging page margins.
                if x0 >= 0.80 or x1 <= 0.20 or y0 >= 0.86 or y1 <= 0.14:
                    continue
                area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
                ink_px = float(blob.get("ink_pixels") or 0.0)
                touches_outer_edge = (x0 <= 0.03 or y0 <= 0.03 or x1 >= 0.97 or y1 >= 0.97)
                if touches_outer_edge and scaf_w > 0 and scaf_h > 0 and ink_px > 0:
                    fill_ratio = ink_px / max(1.0, area * scaf_w * scaf_h)
                    if fill_ratio < 0.12:
                        continue
                if area >= 0.04:
                    stats["large_blobs"] += 1
            except (TypeError, ValueError):
                pass
    return stats


def run_qa(
    md_dir,
    manifest_path=None,
    soft_policy=None,
    report_path=None,
    *,
    slice_id: str | None = None,
    pages_spec: str | None = None,
):
    """Analyze one page at a time and return the authoritative JSON report."""
    policy = soft_policy or os.environ.get("PDF_SOFT_QA_POLICY", "reject")
    if policy not in {"reject", "allow-with-warning"}:
        raise ValueError("PDF_SOFT_QA_POLICY must be reject or allow-with-warning")
    manifest = _load_manifest(manifest_path, md_dir)

    # Resolve optional slice/page filter (C1 fix: allows per-slice QA inside shared md_dir
    # AND full-book QA up to MAX_METADATA_PAGES without hitting the 64-file slice cap).
    slice_record: dict | None = None
    effective_slice_id = slice_id or manifest.get("slice_id")
    if slice_id:
        for s in manifest.get("slices", []) or []:
            if isinstance(s, dict) and s.get("slice_id") == slice_id:
                slice_record = s
                break
        if slice_record is None:
            raise ValueError(f"slice_id '{slice_id}' not found in manifest")

    if slice_record is not None:
        expected_pages = {int(p) for p in slice_record.get("source_pages", []) if str(p).isdigit()}
    else:
        expected_pages = {int(page) for page in manifest.get("pages", []) if str(page).isdigit()}

    subset_filter: set[int] | None = None
    if pages_spec:
        subset_filter = _parse_pages_filter(pages_spec)
        if expected_pages:
            outside = subset_filter - expected_pages
            if outside:
                raise ValueError(f"--pages contains pages outside manifest: {sorted(outside)[:10]}")
        expected_pages = subset_filter
    elif slice_record is not None:
        subset_filter = set(expected_pages)

    # C1 bound selection: keep strict MAX_SLICE_FILES (64) for slice-scoped or manifest-less dirs,
    # while allowing up to MAX_METADATA_PAGES (1,024) for full-job manifests.
    is_full_job = bool(manifest) and not manifest.get("slice_id") and not slice_id
    dir_file_cap = MAX_METADATA_PAGES if (is_full_job or subset_filter is not None) else MAX_SLICE_FILES

    safe_pdf = bool(manifest.get("pdf_vision_only") or manifest.get("mode") == "safe_pdf_metadata_only")
    render_index = _build_render_index(manifest, slice_record)

    report = {
        "version": 1,
        "md_dir": str(Path(md_dir).resolve()),
        "slice_id": effective_slice_id,
        "source_sha256": manifest.get("source_sha256"),
        "policy_fingerprint": manifest.get("policy_fingerprint"),
        "soft_policy": policy,
        "expected_pages": sorted(expected_pages),
        "present_pages": [],
        "missing_pages": [],
        "pages": {},
    }
    if not os.path.isdir(md_dir):
        report["missing_pages"] = sorted(expected_pages)
        for source_page in report["missing_pages"]:
            report["pages"][str(source_page - 1)] = {
                "hard_issues": [_issue("MISSING_PAGE", "hard", "markdown directory is absent")], "soft_issues": []
            }
        report["hard_issue_count"] = len(report["missing_pages"])
        report["soft_issue_count"] = 0
        report["valid_page_hashes"] = {}
        report["overall_status"] = "HARD_FAIL"
        if report_path:
            _write_report_atomic(Path(report_path), report)
        return report

    pages_requiring_vision = set()
    if manifest and not manifest.get("skip_native_extraction"):
        pages_requiring_vision = set(expected_pages)
    skip_visual_audit = bool(manifest.get("skip_visual_audit"))
    visual_candidates = {} if skip_visual_audit else _page_visual_candidates(manifest)

    files = []
    with os.scandir(md_dir) as entries:
        for entry in entries:
            if not entry.name.endswith(".md"):
                continue
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                raise ValueError("slice markdown directory contains a symlink or non-regular entry")
            files.append(entry.name)
            if len(files) > dir_file_cap:
                if dir_file_cap == MAX_SLICE_FILES:
                    raise ValueError(f"slice markdown directory exceeds the {MAX_SLICE_FILES}-file bound")
                raise ValueError(f"markdown directory exceeds the {dir_file_cap}-file bound")
    files.sort()
    canonical_files = []
    for fname in files:
        if CANONICAL_PAGE_RE.fullmatch(fname):
            if subset_filter is not None and (page_num(fname) + 1) not in subset_filter:
                continue
            canonical_files.append(fname)
        else:
            report["pages"].setdefault(fname, {"hard_issues": [], "soft_issues": []})["hard_issues"].append(
                _issue("NON_CANONICAL_FILENAME", "hard", "only page_<zero-based-id>.md is accepted")
            )
    canonical_files.sort(key=page_num)

    SOFT_MARKERS = (
        "Trang có vùng hình/sơ đồ ngoài bbox",
        "thiếu ontology",
        "Mô tả visual ontology quá ngắn",
        "Mô tả visual ontology chưa thể hiện",
        "CV phát hiện vùng đồ họa/logo/con dấu lớn",
    )

    def _classify(issue: str) -> str:
        return "soft" if any(m in issue for m in SOFT_MARKERS) else "hard"

    present_pages = {page_num(fname) + 1 for fname in canonical_files}
    report["present_pages"] = sorted(present_pages)
    report["missing_pages"] = sorted(expected_pages - present_pages)
    for source_page in report["missing_pages"]:
        report["pages"][str(source_page - 1)] = {
            "hard_issues": [_issue("MISSING_PAGE", "hard", "canonical page file is absent")], "soft_issues": []
        }

    for fname in canonical_files:
        page_path = Path(md_dir) / fname
        pnum = page_num(fname)
        page_report = report["pages"].setdefault(str(pnum), {"hard_issues": [], "soft_issues": []})
        if page_path.stat().st_size > MAX_PAGE_MARKDOWN_BYTES:
            page_report["hard_issues"].append(
                _issue("PAGE_SIZE_CAP", "hard", f"page exceeds {MAX_PAGE_MARKDOWN_BYTES} bytes")
            )
            continue
        try:
            content = _read_bounded_text(page_path, MAX_PAGE_MARKDOWN_BYTES)
        except (OSError, UnicodeDecodeError, ValueError) as error:
            page_report["hard_issues"].append(_issue("INVALID_UTF8", "hard", str(error)))
            continue
        page_report["sha256"] = _sha256_file(page_path)
        pnum_1based = pnum + 1
        expected_render = render_index.get(pnum)
        if safe_pdf:
            safe_binding_error = _safe_binding_error(content, expected_render)
            if safe_binding_error:
                page_report["hard_issues"].append(
                    _issue("RENDER_BINDING", "hard", safe_binding_error)
                )
        if expected_pages and pnum_1based not in expected_pages:
            page_report["hard_issues"].append(
                _issue("UNEXPECTED_PAGE", "hard", "page is outside the manifest's exact source-page set")
            )

        scaf_data: dict | None = None
        scaf_path_raw = (expected_render or {}).get("scaffold_path")
        if scaf_path_raw and Path(str(scaf_path_raw)).is_file():
            try:
                scaf_data = _load_bounded_json(Path(str(scaf_path_raw)), 8 * 1024 * 1024, "CV scaffold")
            except ValueError:
                scaf_data = None
        scaf_stats = _analyze_scaffold_coverage(scaf_data)

        # M3 + Zero-Omission Gate A: honor BLANK_PAGE_RE only if empty AND CV scaffold found no content.
        if BLANK_PAGE_RE.search(content):
            non_comment = HTML_COMMENT_RE.sub("", content).strip()
            if not non_comment:
                if (
                    (scaf_stats["reliable_lines"] >= 2 and scaf_stats["reliable_chars"] >= 35)
                    or scaf_stats["ruled_multi_cell_tables"] > 0
                    or (scaf_stats["ink_bands"] >= 5 and scaf_stats["dark_ratio"] >= 0.035)
                    or scaf_stats["large_blobs"] > 0
                ):
                    page_report["hard_issues"].append(
                        _issue(
                            "FALSE_BLANK_PAGE",
                            "hard",
                            f"page marked TRANG TRỐNG but CV scaffold detected content "
                            f"(lines={scaf_stats['reliable_lines']}, chars={scaf_stats['reliable_chars']}, "
                            f"tables={scaf_stats['ruled_multi_cell_tables']}, ink_bands={scaf_stats['ink_bands']})",
                        )
                    )
                continue
            page_report["hard_issues"].append(
                _issue("BLANK_MARKER_WITH_CONTENT", "hard", "blank-page marker present alongside non-empty content")
            )

        if QA_WARNING_RE.search(content):
            severity = "hard" if safe_pdf else "soft"
            page_report[f"{severity}_issues"].append(
                _issue("FORCE_ACCEPT_FORBIDDEN" if safe_pdf else "QA_WARNING", severity, "force-accepted pages are not valid safe artifacts")
            )
            continue

        # Zero-Omission Gate B: block leaked VLM internal thoughts / system prompt text.
        if THOUGHT_LEAK_RE.search(content) or has_leaked_vision_source(content):
            page_report["hard_issues"].append(
                _issue("MODEL_THOUGHT_LEAK", "hard", "leaked internal model chain-of-thought or system prompt instruction")
            )

        issues = []
        seen_page_ids: set[str] = set()

        # Check 1: Anchor + Normalized Coordinates (shared strict parser)
        anchors = ANCHOR_RE.findall(content)
        if not anchors:
            issues.append("[CRITICAL] Thiếu hoàn toàn thẻ neo <a id='X-Y'>")
        for m_bad in MALFORMED_ANCHOR_RE.finditer(content):
            snippet = m_bad.group(0)[:60]
            issues.append(
                f"[CRITICAL] Thẻ neo <a id=...> viết sai cú pháp đóng ({snippet}) — bắt buộc đóng đúng `</a>`"
            )
        for a_id, box in anchors:
            if a_id in seen_page_ids:
                issues.append(f"[CRITICAL] Chunk '{a_id}' bị lặp trong cùng một trang")
            seen_page_ids.add(a_id)
            if not a_id.startswith(f"{pnum}-"):
                issues.append(f"[CRITICAL] Chunk '{a_id}' belongs to a different zero-based page")
            if not box:
                issues.append(
                    f"[CRITICAL] Chunk '{a_id}' thiếu thuộc tính "
                    f"box='[left, top, right, bottom]'"
                )
            elif not _validate_box(box):
                issues.append(
                    f"[CRITICAL] Chunk '{a_id}' box sai. "
                    f"Bắt buộc 4 Float trong [0.00, 1.00] (VD: [0.12, 0.25, 0.9, 0.3])"
                )

        # Check 2: Markdown table ban
        if MD_TABLE_RE.search(content):
            issues.append(
                "[CRITICAL] Dùng bảng Markdown |---| "
                "(Bắt buộc dùng HTML <table>)"
            )

        # Check 3: Cell-Level Grounding (prefix + uniqueness enforced on <table> and <td>/<th>)
        if TABLE_HTML_RE.search(content):
            tables = TABLE_HTML_RE.findall(content)
            table_ids = TABLE_ID_RE.findall(content)
            if len(tables) > len(table_ids):
                issues.append("[CRITICAL] Có thẻ <table> bị thiếu thuộc tính 'id'")
            for tid in table_ids:
                if tid in seen_page_ids:
                    issues.append(f"[CRITICAL] ID bảng '{tid}' bị trùng trong cùng một trang")
                seen_page_ids.add(tid)
                if not tid.startswith(f"{pnum}-"):
                    issues.append(f"[CRITICAL] ID bảng '{tid}' sai tiền tố trang '{pnum}-'")

            tds = len(TD_TAG_RE.findall(content))
            td_ids = TD_WITH_ID_RE.findall(content)
            if tds > len(td_ids):
                issues.append(
                    f"[CRITICAL] Bảng có {tds} ô dữ liệu, "
                    f"nhưng chỉ {len(td_ids)} ô có 'id'. "
                    f"(Vi phạm Cell-level Grounding)"
                )
            for cid in td_ids:
                if cid in seen_page_ids:
                    issues.append(f"[CRITICAL] ID ô bảng '{cid}' bị trùng trong cùng một trang")
                seen_page_ids.add(cid)
                if not cid.startswith(f"{pnum}-"):
                    issues.append(f"[CRITICAL] ID ô bảng '{cid}' sai tiền tố trang '{pnum}-'")

        # Check 4: native vision provenance
        if pages_requiring_vision and pnum_1based in pages_requiring_vision and not safe_pdf and not VISION_SOURCE_RE.search(content):
            issues.append(
                "[CRITICAL] Thiếu marker `<!-- VISION_SOURCE: ... -->`. "
                "Trang này phải được trích xuất từ ảnh PNG bằng model agy đang chạy, "
                "không được dump text từ Docling/generate_md.py."
            )

        # Check 5: visual semantics & zero-omission coverage gates
        page_candidates = visual_candidates.get(pnum_1based, [])
        has_html_table = bool(TABLE_HTML_RE.search(content))
        ontology_blocks = iter_ontology_blocks(content)
        figures = [body for kind, body in ontology_blocks if kind in {"figure", "diagram"}]
        non_margin_ontology = [
            body for kind, body in ontology_blocks
            if kind in {"figure", "diagram", "logo", "attestation", "scan_code", "card"}
        ]

        visible_body_chars = extract_visible_body_chars(content)
        # Zero-Omission Gate C: reject anchor-only empty pages with 0 text and 0 visual blocks.
        if visible_body_chars == 0 and not ontology_blocks:
            page_report["hard_issues"].append(
                _issue("EMPTY_PAGE_CONTENT", "hard", "anchor-only empty page contains zero visible text and zero visual blocks")
            )
        # Zero-Omission Gate D: reject dropped content on short/medium pages against CV scaffold.
        if (
            scaf_stats["reliable_lines"] >= 2
            and scaf_stats["reliable_chars"] >= 40
            and not figures
            and visible_body_chars < max(15, int(scaf_stats["reliable_chars"] * 0.22))
        ):
            page_report["hard_issues"].append(
                _issue(
                    "OMITTED_SHORT_PAGE_TEXT",
                    "hard",
                    f"extracted body text ({visible_body_chars} chars) dropped content vs CV scaffold "
                    f"({scaf_stats['reliable_chars']} chars across {scaf_stats['reliable_lines']} lines)",
                )
            )
        # Zero-Omission Gate E: reject severely truncated dense prose pages against CV scaffold.
        elif (
            scaf_stats["reliable_lines"] >= 8
            and scaf_stats["reliable_chars"] >= 350
            and not figures
            and visible_body_chars < int(scaf_stats["reliable_chars"] * 0.45)
        ):
            page_report["hard_issues"].append(
                _issue(
                    "TRUNCATED_PAGE_TEXT",
                    "hard",
                    f"page text appears truncated ({visible_body_chars}/{scaf_stats['reliable_chars']} non-ws chars vs CV scaffold)",
                )
            )

        # Zero-Omission Gate F: reject bottom-third truncation when scaffold has dense bottom text.
        parsed_boxes = [pb for _, b in anchors if b for pb in (parse_normalized_box(b),) if pb is not None]
        if (
            parsed_boxes
            and scaf_stats["reliable_lines"] >= 10
            and scaf_stats["bottom_lines"] >= 3
            and scaf_stats["bottom_chars"] >= 90
            and not figures
            and max(pb[3] for pb in parsed_boxes) < 0.60
            and visible_body_chars < int(scaf_stats["reliable_chars"] * 0.72)
        ):
            page_report["hard_issues"].append(
                _issue(
                    "OMITTED_BOTTOM_SECTION",
                    "hard",
                    "bottom third of page contains reliable text lines in CV scaffold but all grounded chunks end above y=0.60",
                )
            )

        # Zero-Omission Gate G: reject omitted multi-cell ruled tables (>= 6 cells) detected by CV.
        if safe_pdf and scaf_stats["ruled_multi_cell_tables"] > 0 and not has_html_table and not figures:
            page_report["hard_issues"].append(
                _issue(
                    "MISSING_RULED_TABLE",
                    "hard",
                    f"CV detected {scaf_stats['ruled_multi_cell_tables']} multi-cell ruled table(s) (>=6 cells) but output lacks HTML <table>",
                )
            )

        # Zero-Omission Gate H: pure-CV dense scan truncation check (zero external OCR dependency).
        if (
            scaf_stats["ink_bands"] >= 12
            and scaf_stats["dark_ratio"] >= 0.045
            and not non_margin_ontology
            and not has_html_table
            and visible_body_chars < 65
        ):
            page_report["hard_issues"].append(
                _issue(
                    "TRUNCATED_SCAN_INK_BANDS",
                    "hard",
                    f"dense scanned page ({scaf_stats['ink_bands']} CV ink bands, dark_ratio={scaf_stats['dark_ratio']:.3f}) "
                    f"yielded only {visible_body_chars} body chars",
                )
            )

        scaffold_needs_figure = bool(scaf_stats["has_diagonal_overlay"])
        scaffold_large_blobs = int(scaf_stats["large_blobs"])

        if page_candidates and not figures and not has_html_table:
            issues.append(
                "[CRITICAL] Trang có vùng hình/sơ đồ ngoài bbox text Docling nhưng không có "
                "`<:: ... : figure ::>` hoặc HTML table. Bắt buộc mở lại PNG và mô tả visual semantics."
            )
        if scaffold_needs_figure and not figures:
            issues.append(
                "[CRITICAL] CV phát hiện đường chéo/mũi tên chồng lên bảng nhưng thiếu ontology "
                "`<:: mô tả chi tiết : figure ::>`."
            )
        # Connected-component visual_blobs on scanned pages can merge TOC dotted leaders or
        # watermark banners; only treat large_blobs as missing-figure evidence when page body text is sparse.
        sparse_text_page = visible_body_chars < 140 and len(anchors) < 4
        if scaffold_large_blobs > 0 and sparse_text_page and not non_margin_ontology and not has_html_table:
            issues.append(
                f"[CRITICAL] CV phát hiện vùng đồ họa/logo/con dấu lớn ({scaffold_large_blobs} vùng) "
                "nhưng trang chưa có ontology `<:: ... : figure/logo/attestation ::>`."
            )
        has_cv_visual_signal = (
            scaf_data is None
            or (scaffold_large_blobs > 0 and sparse_text_page)
            or bool(page_candidates)
            or scaffold_needs_figure
        )
        if VISUAL_KEYWORD_RE.search(content) and has_cv_visual_signal and not figures and not has_html_table:
            issues.append(
                "[CRITICAL] Nội dung nhắc tới hình/đồ/sơ đồ/biểu đồ nhưng thiếu ontology "
                "`<:: mô tả chi tiết : figure ::>`."
            )
        for desc in figures:
            normalized = re.sub(r"\s+", " ", desc)
            if len(normalized) < 80:
                issues.append(
                    "[CRITICAL] Mô tả visual ontology quá ngắn. Cần mô tả chi tiết nhãn, "
                    "nút/ô, đường nối, vị trí và quan hệ."
                )
            elif not RELATION_DETAIL_RE.search(normalized):
                issues.append(
                    "[CRITICAL] Mô tả visual ontology chưa thể hiện cấu trúc/quan hệ "
                    "(nút, đường nối, hàng/cột, vị trí...)."
                )

        for issue in issues:
            severity = _classify(issue)
            code = re.sub(r"[^A-Z0-9]+", "_", issue.upper()).strip("_")[:80]
            page_report[f"{severity}_issues"].append(_issue(code, severity, issue))

    hard_count = sum(len(page.get("hard_issues", [])) for page in report["pages"].values())
    soft_count = sum(len(page.get("soft_issues", [])) for page in report["pages"].values())
    report["hard_issue_count"] = hard_count
    report["soft_issue_count"] = soft_count
    report["valid_page_hashes"] = {
        page_id: page["sha256"] for page_id, page in report["pages"].items()
        if not page.get("hard_issues") and (policy == "allow-with-warning" or not page.get("soft_issues")) and page.get("sha256")
    }
    if hard_count:
        report["overall_status"] = "HARD_FAIL"
    elif soft_count and policy == "reject":
        report["overall_status"] = "SOFT_REJECT"
    elif soft_count:
        report["overall_status"] = "PASS_WITH_WARNINGS"
    else:
        report["overall_status"] = "PASS"
    if report_path:
        _write_report_atomic(Path(report_path), report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--md-dir", default=None)
    parser.add_argument("--manifest", default=None)
    parser.add_argument("--report", default=None)
    parser.add_argument("--slice-id", default=None, help="Validate only one slice from manifest.slices")
    parser.add_argument("--pages", default=None, help="1-based page filter, e.g. '1-4' or '42,410'")
    parser.add_argument("--soft-policy", choices=("reject", "allow-with-warning"), default=None)
    args = parser.parse_args()
    md_dir = args.md_dir or os.path.join(
        os.getcwd(), ".agents", "temp", "temp_md"
    )
    report_path = args.report or str(Path(md_dir) / "qa_report.json")
    try:
        report = run_qa(
            md_dir,
            args.manifest,
            args.soft_policy,
            report_path,
            slice_id=args.slice_id,
            pages_spec=args.pages,
        )
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({"status": report["overall_status"], "report": report_path,
                      "hard": report["hard_issue_count"], "soft": report["soft_issue_count"]}))
    raise SystemExit(0 if report["overall_status"] in {"PASS", "PASS_WITH_WARNINGS"} else (1 if report["hard_issue_count"] else 2))
