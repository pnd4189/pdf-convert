#!/usr/bin/env bash
# prepare_native_workspace.sh — preprocessing only for agy (Antigravity CLI) native-model PDF conversion.
#
# This script intentionally stops before vision extraction. The active agy
# slash-command model must inspect rendered page images itself and write
# page_N.md files. Do not call any model subprocess, Google GenAI SDKs, Vertex,
# or any API-key path from here.
set -euo pipefail

SOURCE_SCRIPT_DIR="${PDF_CONVERT_SOURCE_SCRIPT_DIR:-/home/dung/ANTIGRAVITY/.agent/skills/pdf-vision-parser/scripts}"
if [[ ! -d "$SOURCE_SCRIPT_DIR" ]]; then
    SOURCE_SCRIPT_DIR="/home/dung/VIBE_CODING/skill/pdf-vision-parser/scripts"
fi
if [[ ! -d "$SOURCE_SCRIPT_DIR" ]]; then
    echo "ERROR: pdf-vision-parser scripts not found. Set PDF_CONVERT_SOURCE_SCRIPT_DIR." >&2
    exit 1
fi

PYTHON="${HOME}/.claude/skills/.venv/bin/python3"
if [[ ! -x "$PYTHON" ]]; then
    PYTHON="$(command -v python3)"
fi

python_has_module() {
    "$1" -c "import $2" >/dev/null 2>&1
}

FITZ_PYTHON="$PYTHON"
if ! python_has_module "$FITZ_PYTHON" fitz && command -v python3 >/dev/null && python3 -c "import fitz" >/dev/null 2>&1; then
    FITZ_PYTHON="$(command -v python3)"
fi
export HF_HUB_OFFLINE=1

INPUT_FILE=""
OUTPUT_NAME=""
FAST_MODE=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --fast)        FAST_MODE=true; shift ;;
        --keep-temp)   shift ;;
        --name)        OUTPUT_NAME="$2"; shift 2 ;;
        -*)            echo "Unknown flag: $1" >&2; exit 1 ;;
        *)             INPUT_FILE="$1"; shift ;;
    esac
done

if [[ -z "$INPUT_FILE" ]]; then
    echo "Usage: prepare_native_workspace.sh <input_file> [--fast] [--keep-temp] [--name <output_name>]" >&2
    exit 1
fi

if [[ ! -f "$INPUT_FILE" ]]; then
    echo "ERROR: File not found: $INPUT_FILE" >&2
    exit 1
fi

if [[ -z "$OUTPUT_NAME" ]]; then
    OUTPUT_NAME="$(basename "${INPUT_FILE%.*}")"
fi
FILE_EXT="${INPUT_FILE##*.}"
FILE_EXT="${FILE_EXT,,}"
if [[ "$FILE_EXT" == "pdf" && ! "$OUTPUT_NAME" =~ ^[A-Za-z0-9._-]{1,48}$ ]]; then
    echo "ERROR: safe PDF output name must be 1-48 ASCII letters, digits, dot, underscore, or hyphen." >&2
    exit 1
fi

if [[ "$FILE_EXT" == "pdf" && -z "${PDF_CONVERT_TEMP_ROOT:-}" ]]; then
    echo "ERROR: PDF_CONVERT_TEMP_ROOT is required for safe PDF preparation; refusing /tmp fallback." >&2
    exit 1
fi
TEMP_ROOT="${PDF_CONVERT_TEMP_ROOT:-/tmp}"
if [[ "$TEMP_ROOT" != /* ]]; then
    echo "ERROR: PDF_CONVERT_TEMP_ROOT must be absolute." >&2
    exit 1
fi
mkdir -p "$TEMP_ROOT"
if [[ "$FILE_EXT" == "pdf" ]]; then
    if [[ -L "$TEMP_ROOT" || "$(stat -c '%u' "$TEMP_ROOT")" != "$EUID" ]]; then
        echo "ERROR: PDF_CONVERT_TEMP_ROOT must be a real directory owned by the invoking user." >&2
        exit 1
    fi
    if [[ "$(stat -c '%a' "$TEMP_ROOT")" != "700" ]]; then
        echo "ERROR: PDF_CONVERT_TEMP_ROOT must be private (0700)." >&2
        exit 1
    fi
fi
TEMP_BASE="${TEMP_ROOT%/}/pdf_convert_${OUTPUT_NAME}"
TEMP_PNG="${TEMP_BASE}/temp_png"
TEMP_MD="${TEMP_BASE}/temp_md"
mkdir -p "$TEMP_PNG" "$TEMP_MD"

IS_EPUB=false
[[ "$FILE_EXT" == "epub" ]] && IS_EPUB=true

echo "[prepare_native] input: $INPUT_FILE (format: $FILE_EXT)" >&2
echo "[prepare_native] output name: $OUTPUT_NAME" >&2
echo "[prepare_native] workspace: $TEMP_BASE" >&2
echo "[prepare_native] mode: ACTIVE_GEMINI_CLI_MODEL_ONLY (no subprocess Gemini/API)" >&2

# PDF preparation is deliberately metadata-only. The safe supervisor renders
# one declared slice later through step1.5_render_pages.py, so preparation can
# never create a document-wide PNG set or reach the Docling PDF route.
if [[ "$FILE_EXT" == "pdf" ]]; then
    if ! python_has_module "$FITZ_PYTHON" fitz; then
        echo "ERROR: PyMuPDF (fitz) is required for bounded PDF preparation." >&2
        exit 1
    fi
    OUTPUT_DIR="${PDF_OUTPUT_DIR:-$PWD/pdf-convert-output}"
    mkdir -p "$OUTPUT_DIR"
    MANIFEST="${TEMP_BASE}/native_manifest.json"
    "$FITZ_PYTHON" - "$INPUT_FILE" "$OUTPUT_NAME" "$TEMP_BASE" "$TEMP_PNG" "$TEMP_MD" "$OUTPUT_DIR" > "$MANIFEST" <<'PY'
import hashlib
import json
import math
import os
import sys
from pathlib import Path
import fitz

source, output_name, workspace, png_dir, md_dir, output_dir = sys.argv[1:]
source_path = Path(source).resolve()
stat = source_path.stat()
digest = hashlib.sha256()
with source_path.open("rb") as handle:
    for block in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(block)

document = fitz.open(source_path)
try:
    pages = []
    largest_300 = 0
    for index, page in enumerate(document):
        if index >= 1_024:
            raise SystemExit("ERROR: PDF metadata exceeds the 1,024-page safety bound")
        width, height = float(page.rect.width), float(page.rect.height)
        pixels_300 = math.ceil(width * 300 / 72) * math.ceil(height * 300 / 72)
        largest_300 = max(largest_300, pixels_300)
        pages.append({"source_page": index + 1, "page_id": index,
                      "width_points": width, "height_points": height})
finally:
    document.close()

pixel_budget = int(os.environ.get("PDF_RENDER_PIXEL_BUDGET", "20000000"))
slice_pixel_budget = int(os.environ.get("PDF_RENDER_SLICE_PIXEL_BUDGET", "40000000"))
if pixel_budget <= 0 or slice_pixel_budget <= 0:
    raise SystemExit("ERROR: render pixel budgets must be positive")
if stat.st_size > 200_000_000 or largest_300 > pixel_budget:
    dpi, slice_size, reason = 200, 1, "large_file_or_extreme_page"
elif stat.st_size > 50_000_000 or len(pages) > 200:
    dpi, slice_size, reason = 250, 2, "large_or_long_document"
else:
    dpi, slice_size, reason = 300, 4, "normal_document"
largest_pixels = max((math.ceil(p["width_points"] * dpi / 72) * math.ceil(p["height_points"] * dpi / 72) for p in pages), default=0)
quality_warning = None
if dpi == 200 and largest_pixels > pixel_budget:
    dpi = 150
    largest_pixels = max((math.ceil(p["width_points"] * dpi / 72) * math.ceil(p["height_points"] * dpi / 72) for p in pages), default=0)
    reason, quality_warning = "large_page_200_to_150_dpi", "reduced_to_150_dpi_for_pixel_budget"
if largest_pixels > pixel_budget:
    raise SystemExit(f"ERROR: one PDF page exceeds the {pixel_budget}-pixel safe render budget at {dpi} DPI")
slice_size = max(1, min(slice_size, slice_pixel_budget // max(largest_pixels, 1)))

slices = []
for start in range(1, len(pages) + 1, slice_size):
    end = min(len(pages), start + slice_size - 1)
    slices.append({"slice_id": f"slice-{start:04d}-{end:04d}", "source_page_start": start,
                   "source_page_end": end, "page_id_start": start - 1, "page_id_end": end - 1})

print(json.dumps({
    "version": 2,
    "mode": "safe_pdf_metadata_only",
    "pdf_vision_only": True,
    "skip_visual_audit": True,
    "skip_native_extraction": False,
    "input_file": str(source_path),
    "source_basename": source_path.name,
    "source_sha256": digest.hexdigest(),
    "source_bytes": stat.st_size,
    "output_name": output_name,
    "workspace": workspace,
    "png_dir": png_dir,
    "md_dir": md_dir,
    "canonical_md_dir": md_dir,
    "pages": [page["source_page"] for page in pages],
    "page_count": len(pages),
    "page_mapping": pages,
    "slices": slices,
    "render_profile": {"dpi": dpi, "slice_size": slice_size, "pixel_budget": pixel_budget,
                       "slice_pixel_budget": slice_pixel_budget,
                       "largest_page_pixels": largest_pixels, "reason": reason,
                       "quality_warning": quality_warning},
    "visual_candidates": [],
    "output_json": str((Path(output_dir).resolve() / f"{output_name}.json")),
}, ensure_ascii=False, indent=2))
PY
    echo "[prepare_native] READY (metadata only): $MANIFEST" >&2
    echo "$MANIFEST"
    exit 0
fi

if [[ "$FILE_EXT" == "pdf" && "$FAST_MODE" == "false" ]]; then
    if python_has_module "$FITZ_PYTHON" fitz; then
        AVG_CHARS=$("$FITZ_PYTHON" -c "
import fitz, sys
try:
    doc = fitz.open(sys.argv[1])
    total = sum(len(p.get_text()) for p in doc)
    n = max(len(doc), 1)
    print(total // n)
    doc.close()
except Exception:
    print(999)
" "$INPUT_FILE" 2>/dev/null || echo "999")
    else
        AVG_CHARS=999
    fi
    if [[ "$AVG_CHARS" -lt 5 ]]; then
        echo "[prepare_native] detected scanned PDF (avg ${AVG_CHARS} chars/page) -> fast render mode" >&2
        FAST_MODE=true
    fi
fi

CACHE_JSON_PATH=""
if [[ "$FAST_MODE" == "false" ]]; then
    echo "[prepare_native] STEP 0: cache check" >&2
    CACHE_RESULT=$("$PYTHON" "$SOURCE_SCRIPT_DIR/step0_cache_check.py" "$INPUT_FILE")
    CACHED=$(echo "$CACHE_RESULT" | python3 -c "import sys,json; d=json.load(sys.stdin); print(str(d['cached']).lower())")
    CACHE_KEY=$(echo "$CACHE_RESULT" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['key'])")
    CACHE_JSON_PATH=$(echo "$CACHE_RESULT" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['path'])")
    echo "[prepare_native] cache hit: $CACHED (key: ${CACHE_KEY:0:16}...)" >&2

    if [[ "$CACHED" == "false" ]]; then
        echo "[prepare_native] STEP 1: Docling parse" >&2
        CACHE_JSON_PATH=$("$PYTHON" "$SOURCE_SCRIPT_DIR/step1_docling_parse.py" "$INPUT_FILE" --cache-key "$CACHE_KEY")
        echo "[prepare_native] Docling cache written: $CACHE_JSON_PATH" >&2
    fi

    echo "[prepare_native] STEP 1.5: render pages" >&2
    if ! "$PYTHON" "$SOURCE_SCRIPT_DIR/step1.5_render_pages.py" "$CACHE_JSON_PATH" "$TEMP_PNG" "$INPUT_FILE"; then
        echo "[prepare_native] WARNING: page rendering failed — native extraction may be text-only" >&2
        touch "$TEMP_PNG/.skip"
    fi
else
    echo "[prepare_native] STEP 1 (fast): PDF split via step1_split.py" >&2
    "$FITZ_PYTHON" "$SOURCE_SCRIPT_DIR/step1_split.py" "$INPUT_FILE" "$TEMP_PNG"
    PAGE_COUNT=$(find "$TEMP_PNG" -maxdepth 1 -name '*.png' | wc -l)
    CACHE_JSON_PATH="${TEMP_BASE}/fast_cache.json"
    "$PYTHON" -c "
import json
pages = [{'page_no': i, 'elements': [], 'tables': [], 'size': [0, 0]} for i in range(1, $PAGE_COUNT + 1)]
print(json.dumps({'version': 'fast-native', 'source_hash': '', 'format': 'pdf', 'pages': pages}))
" > "$CACHE_JSON_PATH"
fi

EPUB_SKIP_GEMINI=false
if [[ "$IS_EPUB" == "true" && "$FAST_MODE" == "false" && -n "$CACHE_JSON_PATH" ]]; then
    echo "[prepare_native] STEP 1.7: EPUB fast-path routing" >&2
    EPUB_ROUTE_RESULT=$("$PYTHON" "$SOURCE_SCRIPT_DIR/step1_7_epub_route.py" "$CACHE_JSON_PATH" "$TEMP_MD" "$TEMP_BASE")
    echo "[prepare_native] EPUB routing: $EPUB_ROUTE_RESULT" >&2

    EPUB_GEMINI_CACHE=$(echo "$EPUB_ROUTE_RESULT" | grep -oP 'media_cache=\K[^\s]+' || true)
    MEDIA_COUNT=$(echo "$EPUB_ROUTE_RESULT" | grep -oP 'media_pages=\K\d+' || echo "0")
    if [[ -n "$EPUB_GEMINI_CACHE" && "$MEDIA_COUNT" -gt "0" ]]; then
        CACHE_JSON_PATH="$EPUB_GEMINI_CACHE"
        echo "[prepare_native] EPUB: $MEDIA_COUNT media page(s) queued for native model extraction" >&2
    else
        echo "[prepare_native] EPUB: all text-only — native vision step skipped" >&2
        EPUB_SKIP_GEMINI=true
    fi
fi

MANIFEST="${TEMP_BASE}/native_manifest.json"
"$PYTHON" - "$INPUT_FILE" "$OUTPUT_NAME" "$TEMP_BASE" "$TEMP_PNG" "$TEMP_MD" "$CACHE_JSON_PATH" "$EPUB_SKIP_GEMINI" "$SOURCE_SCRIPT_DIR" > "$MANIFEST" <<'PY'
import json
import sys
from pathlib import Path
import importlib.util

input_file, output_name, temp_base, png_dir, md_dir, cache_json, skip_native, source_script_dir = sys.argv[1:]
pages = []
cache_path = Path(cache_json)
if cache_json and cache_path.exists():
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        pages = [p.get("page_no") for p in data.get("pages", []) if p.get("page_no") is not None]
    except Exception:
        pages = []
if not pages:
    pages = sorted(int(p.stem) for p in Path(png_dir).glob("*.png") if p.stem.isdigit())

visual_candidates = []
visual_audit_path = Path(source_script_dir) / "visual_audit.py"
if cache_json and visual_audit_path.exists() and not (Path(png_dir) / ".skip").exists():
    spec = importlib.util.spec_from_file_location("pdf_convert_visual_audit", visual_audit_path)
    if spec and spec.loader:
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        visual_candidates = module.build_visual_candidates(cache_json, png_dir)

print(json.dumps({
    "mode": "active_gemini_cli_model_only",
    "input_file": input_file,
    "output_name": output_name,
    "workspace": temp_base,
    "png_dir": png_dir,
    "md_dir": md_dir,
    "docling_cache": cache_json,
    "visual_candidates": visual_candidates,
    "skip_native_extraction": skip_native.lower() == "true",
    "pages": pages,
    "page_count": len(pages),
    "output_json": f"/home/dung/ANTIGRAVITY/SÁCH CONVERT/{output_name}.json",
}, ensure_ascii=False, indent=2))
PY

echo "[prepare_native] READY: $MANIFEST" >&2
echo "[prepare_native] Rendered pages: $TEMP_PNG" >&2
echo "[prepare_native] Markdown output dir: $TEMP_MD" >&2
echo "$MANIFEST"
