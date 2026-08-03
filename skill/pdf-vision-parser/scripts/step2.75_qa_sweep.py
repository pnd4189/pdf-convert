#!/usr/bin/env python3
"""
step2.75_qa_sweep.py — Final QA Sweep (Landing.AI ADE Standard)

Checks:
  1. Anchor IDs + Normalized box coordinates (0.00-1.00)
  2. Markdown table ban (must use HTML <table>)
  3. Cell-level Grounding (<table>, <td>, <th> must have id)
  4. Native vision provenance marker when a manifest is available
  5. Figure/diagram semantic description for pages with visual candidates

Exit codes:
  0 = PASS
  1 = HARD critical (anchor / box / table / vision-provenance) — must repair
  2 = SOFT critical only (figure ontology / visual-keyword references) — let
      caller decide whether to retry or accept (re-running Gemini rarely fixes
      these because they're textual context calls, not actual page contents)
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

# Regex chuẩn Landing.AI
ANCHOR_RE = re.compile(
    r"""<a\s+id\s*=\s*['"](\d+-\d+)['"]\s*(?:box\s*=\s*['"]([^'"]+)['"])?\s*>\s*</a>""",
    re.IGNORECASE,
)

# Permissive coord token: accepts plain decimals AND scientific notation
# (e.g. 5.4851e-01). Range validation is done numerically below so a valid
# float just written in e-notation no longer trips a CRITICAL.
COORD_TOKEN_RE = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")


def _validate_box(box_str: str) -> bool:
    """Return True if box_str is '[a, b, c, d]' with 4 floats in [0, 1].

    Accepts scientific notation. Used instead of a strict regex so that
    Gemini-emitted coords like 5.4851e-01 (= 0.54851) validate cleanly.
    """
    if not box_str:
        return False
    body = box_str.strip()
    if not (body.startswith("[") and body.endswith("]")):
        return False
    tokens = COORD_TOKEN_RE.findall(body)
    if len(tokens) != 4:
        return False
    try:
        coords = [float(t) for t in tokens]
    except ValueError:
        return False
    return all(0.0 <= c <= 1.0 for c in coords)

MD_TABLE_RE = re.compile(r"\|[\s-]*-{3,}[\s-]*\|")
TABLE_HTML_RE = re.compile(r"<table[^>]*>", re.IGNORECASE)
TABLE_ID_RE = re.compile(r"<table[^>]+id\s*=\s*['\"]\d+-\d+['\"]", re.IGNORECASE)
# The tag name must end here: without the lookahead, `<t[dh][^>]*>` also matches
# <thead>, <tbody> and <tfoot>, which carry no id and are not data cells. Every
# table using <thead> was then reported as one cell short of grounded and failed
# QA on a defect the model could not fix, exhausting its retries.
TD_TAG_RE = re.compile(r"<t[dh](?=[\s/>])[^>]*>", re.IGNORECASE)
TD_WITH_ID_RE = re.compile(r"<t[dh](?=[\s/>])[^>]*id\s*=\s*['\"]\d+-\d+['\"][^>]*>", re.IGNORECASE)
BLANK_PAGE_RE = re.compile(r"<!--\s*TRANG TRỐNG\s*-\s*ĐÃ XÁC MINH\s*-->")
# Pages that the driver has already marked as "force-accepted" (stuck after
# all retries). QA must not loop on these; they're already partial output.
QA_WARNING_RE = re.compile(r"<!--\s*QA_WARNING\s*:", re.IGNORECASE)
VISION_SOURCE_RE = re.compile(r"<!--\s*VISION_SOURCE\s*:\s*[^>]+-->", re.IGNORECASE)
ONTOLOGY_RE = re.compile(r"<::\s*(.*?)\s*:\s*(figure|logo|scan_code|attestation|marginalia)\s*::>", re.IGNORECASE | re.DOTALL)
FIGURE_RE = re.compile(r"<::\s*(.*?)\s*:\s*figure\s*::>", re.IGNORECASE | re.DOTALL)
# Match REFERENCES to a visual on the page, not topical mentions of visual
# concepts. Vietnamese astrology/feng-shui prose uses words like "đồ", "hình",
# "tinh đồ" as domain terms — those alone must not trigger a figure-ontology
# requirement. We only flag when the text clearly points at a visual artifact:
# numbered captions, "xem/như hình/đồ", "see/as shown in figure", CJK 图/圖
# captions, etc.
VISUAL_KEYWORD_RE = re.compile(
    r"(?:"
    # Numbered visual captions: "hình 1", "biểu đồ 2.3", "sơ đồ A", "figure 4-b"
    # Caption labels are digits, or a single uppercase letter, optionally
    # followed by .digit/-digit. We intentionally exclude word-like labels
    # (e.g. "hình thức", "đồ thị" in plain prose) to avoid false positives.
    r"(?:biểu\s*đồ|sơ\s*đồ|hình(?:\s*vẽ|\s*minh\s*họa)?|figure|fig\.?|diagram|chart)"
    r"\s*[:#]?\s*(?:\d+(?:[\.\-][\dA-Za-z]+)?|[A-Z](?:[\.\-][\dA-Za-z]+)?\b)"
    r"|"
    # Explicit deictic references: "xem hình", "như hình bên", "see figure"
    r"(?:xem|như|theo|coi|see|as\s+shown\s+in|as\s+per|refer\s+to)"
    r"\s+(?:bảng|hình|sơ\s*đồ|biểu\s*đồ|đồ\s*thị|figure|diagram|chart|grid)\b"
    r"|"
    # CJK figure-caption markers (number + 图/圖)
    r"(?:图|圖|表)\s*\d+"
    r"|"
    # Position-anchored references: "hình bên dưới/trên/trái/phải"
    r"(?:hình|sơ\s*đồ|biểu\s*đồ|bảng)\s+(?:bên\s+)?(?:trên|dưới|trái|phải|này|sau|trước)"
    r")",
    re.IGNORECASE,
)
RELATION_DETAIL_RE = re.compile(
    r"("
    # Vietnamese spatial/structural vocabulary
    r"đường|nối|liên\s*kết|mũi\s*tên|vị\s*trí|bố\s*cục|quan\s*hệ|ô|hàng|cột|"
    r"vòng|cung|nút|điểm|trái|phải|trên|dưới|cạnh|bên|giữa|chứa|gồm|"
    # English geometric primitives
    r"|node|edge|connection|connector|dashed|solid|circle|circular|rectangle|"
    r"rectangular|square|triangle|polygon|grid|cell|column|row|"
    # English spatial / directional terms
    r"|arrow|points\s+(?:to|toward|rightward|leftward|upward|downward)|pointing|"
    r"above|below|left(?:\s+side)?|right(?:\s+side)?|top|bottom|inside|outside|"
    r"between|adjacent|opposite|center|centre|center(?:ed|er)?|"
    # Layout / labeling cues common in figure descriptions
    r"|labeled|labelled|labeled\s+as|positioned|aligned|arranged|"
    r"branches?|stem|leaf|leaves|tree|graph|chart|diagram|panel|quadrant|"
    # Chinese spatial cues (figures often reference 上/下/左/右)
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


def _expected_render_page(manifest: dict, page_id: int) -> dict | None:
    candidates = manifest.get("rendered_pages", [])
    render_manifest = manifest.get("render_manifest")
    if render_manifest:
        render_path = Path(render_manifest)
        try:
            value = _load_bounded_json(render_path, 1 * 1024 * 1024, "render manifest")
        except ValueError:
            return None
        candidates = value.get("rendered_pages", candidates)
    for item in candidates or []:
        if int(item.get("page_id", -1)) == page_id:
            return item
    return None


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


def run_qa(md_dir, manifest_path=None, soft_policy=None, report_path=None):
    """Analyze one page at a time and return the authoritative JSON report."""
    policy = soft_policy or os.environ.get("PDF_SOFT_QA_POLICY", "reject")
    if policy not in {"reject", "allow-with-warning"}:
        raise ValueError("PDF_SOFT_QA_POLICY must be reject or allow-with-warning")
    manifest = _load_manifest(manifest_path, md_dir)
    expected_pages = {int(page) for page in manifest.get("pages", []) if str(page).isdigit()}
    safe_pdf = bool(manifest.get("pdf_vision_only") or manifest.get("mode") == "safe_pdf_metadata_only")
    report = {
        "version": 1,
        "md_dir": str(Path(md_dir).resolve()),
        "slice_id": manifest.get("slice_id"),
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
        pages_requiring_vision = {int(p) for p in manifest.get("pages", []) if str(p).isdigit()}
    # When manifest says skip_visual_audit (PDF vision-only mode), there is no
    # reliable Docling baseline to decide what "uncovered visual region" means.
    # Trust the Gemini vision extractor and skip the deterministic guardrail.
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
            if len(files) > MAX_SLICE_FILES:
                raise ValueError(f"slice markdown directory exceeds the {MAX_SLICE_FILES}-file bound")
    files.sort()
    canonical_files = []
    for fname in files:
        if CANONICAL_PAGE_RE.fullmatch(fname):
            canonical_files.append(fname)
        else:
            report["pages"].setdefault(fname, {"hard_issues": [], "soft_issues": []})["hard_issues"].append(
                _issue("NON_CANONICAL_FILENAME", "hard", "only page_<zero-based-id>.md is accepted")
            )
    canonical_files.sort(key=page_num)

    # Issue markers that indicate a soft (often non-actionable) problem. These
    # are the false-positive-prone classes — Gemini rarely fixes them on retry
    # because they reflect either Docling-coverage gaps or topical mentions in
    # prose rather than missing extraction work.
    SOFT_MARKERS = (
        "Trang có vùng hình/sơ đồ ngoài bbox",
        "thiếu ontology",
        "Mô tả visual ontology quá ngắn",
        "Mô tả visual ontology chưa thể hiện",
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
        pnum = page_num(fname)
        pnum_1based = pnum + 1
        safe_binding_error = None
        if safe_pdf:
            safe_binding_error = _safe_binding_error(content, _expected_render_page(manifest, pnum))
            if safe_binding_error:
                page_report["hard_issues"].append(
                    _issue("RENDER_BINDING", "hard", safe_binding_error)
                )
        if expected_pages and pnum_1based not in expected_pages:
            page_report["hard_issues"].append(
                _issue("UNEXPECTED_PAGE", "hard", "page is outside the manifest's exact source-page set")
            )
        if BLANK_PAGE_RE.search(content):
            continue

        # Force-accepted (stuck) pages: report them as soft so the driver does
        # not loop, but still surface the warning text for the quality report.
        if QA_WARNING_RE.search(content):
            severity = "hard" if safe_pdf else "soft"
            page_report[f"{severity}_issues"].append(
                _issue("FORCE_ACCEPT_FORBIDDEN" if safe_pdf else "QA_WARNING", severity, "force-accepted pages are not valid safe artifacts")
            )
            continue

        issues = []

        # Check 1: Anchor + Normalized Coordinates
        anchors = ANCHOR_RE.findall(content)
        if not anchors:
            issues.append("[CRITICAL] Thiếu hoàn toàn thẻ neo <a id='X-Y'>")
        seen_anchor_ids = set()
        for a_id, box in anchors:
            if a_id in seen_anchor_ids:
                issues.append(f"[CRITICAL] Chunk '{a_id}' bị lặp trong cùng một trang")
            seen_anchor_ids.add(a_id)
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

        # Check 3: Cell-Level Grounding
        if TABLE_HTML_RE.search(content):
            tables = TABLE_HTML_RE.findall(content)
            tables_with_id = TABLE_ID_RE.findall(content)
            if len(tables) > len(tables_with_id):
                issues.append(
                    "[CRITICAL] Có thẻ <table> bị thiếu thuộc tính 'id'"
                )
            tds = len(TD_TAG_RE.findall(content))
            tds_with_id = len(TD_WITH_ID_RE.findall(content))
            if tds > tds_with_id:
                issues.append(
                    f"[CRITICAL] Bảng có {tds} ô dữ liệu, "
                    f"nhưng chỉ {tds_with_id} ô có 'id'. "
                    f"(Vi phạm Cell-level Grounding)"
                )

        # Check 4: native vision provenance. This catches text-only helper dumps
        # such as generate_md.py; the active agy model must explicitly mark
        # that it inspected the rendered page image.
        if pages_requiring_vision and pnum_1based in pages_requiring_vision and not safe_pdf and not VISION_SOURCE_RE.search(content):
            issues.append(
                "[CRITICAL] Thiếu marker `<!-- VISION_SOURCE: ... -->`. "
                "Trang này phải được trích xuất từ ảnh PNG bằng model agy đang chạy, "
                "không được dump text từ Docling/generate_md.py."
            )

        # Check 5: visual semantics for diagrams/figures. If deterministic image
        # audit found dark visual regions not covered by Docling text/table boxes,
        # Markdown must contain a real figure description or a structured table.
        page_candidates = visual_candidates.get(pnum_1based, [])
        has_html_table = bool(TABLE_HTML_RE.search(content))
        figures = [m.group(1).strip() for m in FIGURE_RE.finditer(content)]
        all_ontology = [m.group(1).strip() for m in ONTOLOGY_RE.finditer(content)]
        if page_candidates and not figures and not has_html_table:
            issues.append(
                "[CRITICAL] Trang có vùng hình/sơ đồ ngoài bbox text Docling nhưng không có "
                "`<:: ... : figure ::>` hoặc HTML table. Bắt buộc mở lại PNG và mô tả visual semantics."
            )
        if VISUAL_KEYWORD_RE.search(content) and not figures:
            issues.append(
                "[CRITICAL] Nội dung nhắc tới hình/đồ/sơ đồ/biểu đồ nhưng thiếu ontology "
                "`<:: mô tả chi tiết : figure ::>`."
            )
        for desc in all_ontology:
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
    parser.add_argument("--soft-policy", choices=("reject", "allow-with-warning"), default=None)
    args = parser.parse_args()
    md_dir = args.md_dir or os.path.join(
        os.getcwd(), ".agents", "temp", "temp_md"
    )
    report_path = args.report or str(Path(md_dir) / "qa_report.json")
    try:
        report = run_qa(md_dir, args.manifest, args.soft_policy, report_path)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({"status": report["overall_status"], "report": report_path,
                      "hard": report["hard_issue_count"], "soft": report["soft_issue_count"]}))
    raise SystemExit(0 if report["overall_status"] in {"PASS", "PASS_WITH_WARNINGS"} else (1 if report["hard_issue_count"] else 2))
