---
name: pdf-convert
description: >-
  Convert PDFs (especially scanned books, complex tables, diagrams, and Vietnamese/CJK layouts)
  to LandingAI-grade Visually Grounded Markdown and ADE JSON with normalized block, table-cell,
  and line-level bounding boxes. Use when OCR-ing or extracting structured JSON with spatial
  coordinates from PDFs, or validating/merging ADE page outputs. Not for plain TXT/DOCX/EPUB
  format conversion without coordinate grounding (use convert-doc) or editing Office files (use officecli).
when_to_use: >-
  Use when the user asks to OCR a PDF, convert a PDF to visually grounded Markdown or LandingAI-style
  ADE JSON with bounding boxes, extract complex tables/horoscope grids/diagrams with coordinates,
  or troubleshoot an existing pdf-convert pipeline output.
compatibility: >-
  Linux (x86_64/arm64). Requires Python 3.10+ venv ($HOME/.claude/skills/.venv/bin/python3)
  with scripts/requirements.txt installed (PyMuPDF, OpenCV, RapidOCR, Pillow). Optional
  systemd user manager with cgroup v2 for bounded batch supervision.
metadata:
  version: "3.1.0"
---

# PDF Convert — LandingAI-Parity ADE Pipeline

Convert PDF documents into verbatim, visually grounded Markdown and structured ADE JSON
(LandingAI Gen1 v1-compatible plus optional Gen2 `dpt-3` OpenAPI v1.1.0 hierarchical `structure`
export). This skill pairs deterministic computer-vision layout/grid detection (ruled and
borderless/shaded tables, BGR/HSV watermark & colored-overlay filtering, hybrid digital+image
OCR, and line boxes) with bounded frontier vision transcription so complex Vietnamese, CJK,
financial statements, multi-column pages, and diagram-overlaid grids match or exceed LandingAI.

## Activation boundary

- **Owns:** Scanned, hybrid, or digital complex-layout PDF extraction to grounded Markdown +
  ADE JSON (normalized `[left, top, right, bottom]` coordinates on blocks, every HTML table
  cell, and text lines), visual ontology (`figure`, `marginalia`, `attestation`, `logo`,
  `scan_code`, `card`), per-slice and full-document QA validation (up to 1,024 pages), and
  single-pass atomic JSON merging.
- **Hand off:**
  - Plain TXT/DOCX/EPUB/MD format conversion or chapter splitting without spatial grounding → `convert-doc`.
  - Editing or creating `.docx`, `.xlsx`, `.pptx` files → `officecli` / `officecli-docx`.
  - Text-only EPUB/DOCX with embedded figures → legacy route (`scripts/step1_docling_parse.py` + `scripts/step1_7_epub_route.py`).

## Outcome

For each target PDF, produce in `PDF_OUTPUT_DIR` (default `<cwd>/pdf-convert-output`):
1. `<name>.json` — single-pass, atomic, stream-validated ADE JSON with clean
   `top_level.full_markdown`, `split_level`, `chunk_level`, and `grounding`/`grounding_map`
   (real `box`/`bbox` + cell `position: {row, col, rowspan, colspan, chunk_id}` + line
   `atomic_grounding`).
2. `<name>.provenance.json` — commit marker with `pipeline_version`, `model_set`, `render_dpi`,
   `slice_size`, `soft_qa_policy`, `policy_fingerprint`, and SHA-256 hashes.
3. `<name>.ade_v2.json` *(optional, with `--export-v2`)* — LandingAI ADE Gen2 (`dpt-3` OpenAPI
   v1.1.0) hierarchical `structure` (`document → page → block → table_cell`) with exact `range`
   offsets, typed `<figure type="DIAGRAM|ILLUSTRATION|CHART|PHOTOGRAPH">`, and `scan_code`.

## Authority and safety boundaries

- **Never process a multi-page PDF inline in one chat turn.** Slice into `1–4` pages per
  worker and isolate each slice in a fresh context (`run_workflow` `pipeline()` or `invoke_subagent`)
  using its dedicated `slices/<slice_id>/render_manifest.json` and `slices/<slice_id>/prompt.txt`.
- **Never shell out to `agy -p`, `agy.real -p`, or `gemini -p`.** Headless `agy` invocation is
  permanently removed and forbidden by the owner's 2026-11-17 Antigravity ToS policy.
- **Never call `aiplatform.googleapis.com` directly or read Google OAuth files.** Every
  headless Gemini extraction (`vertex_gate_vision.py` and `run-folder.sh`) routes solely
  through `http://127.0.0.1:8795` (`X-Gate-Tool: pdf-convert`), runs strictly sequentially (no
  parallel thread pools), and halts without retry on HTTP `423`, `429`, `400`, or `403`.
- **Never write API keys or tokens to disk, logs, or outputs.** Keep any user-supplied
  LandingAI benchmark key strictly in transient process memory.
- **Fail closed on safety caps.** Do not weaken pixel (`20M/page`, `40M/slice`), PNG
  (`32 MiB/slice`), page-count (`1,024`), or disk (`5 GiB` reserve) limits to force a run through.

## Workflow

Use the Python venv `$HOME/.claude/skills/.venv/bin/python3` (see `scripts/requirements.txt`).
Resolve `<skill-dir>` to this skill directory.

### Route A — Interactive Native Vision (default inside an interactive session)

1. **Prepare bounded slices + CV spatial scaffolds (deterministic, zero LLM cost):**
   ```bash
   $HOME/.claude/skills/.venv/bin/python3 <skill-dir>/scripts/prepare_slice_job.py \
     --file "/abs/path/document.pdf" \
     --work-dir "/abs/private/workdir" \
     [--pages "42,410,674"] [--dpi 300] [--slice-size 2] [--clean]
   ```
   This renders bounded PNGs via `scripts/step1.5_render_pages.py` (enforcing slice-wide pixel
   and PNG-byte caps across contiguous or sparse `--pages`), emits per-slice isolated
   `slices/<slice_id>/render_manifest.json` + `slices/<slice_id>/prompt.txt`, and runs
   `scripts/lib/cv_grounding.py` (ruled + borderless/shaded tables, BGR/HSV watermark & colored
   arrow separation, hybrid PDF image OCR, over-inked scan line recovery, 2-column reading order).
2. **Extract each slice in a fresh bounded context:**
   - For a single slice (`1–4` pages), delegate via `invoke_subagent` (or use `run_workflow`
     with `pipeline()` across slices for larger documents so every slice gets a fresh agent).
   - Give the slice worker ONLY: its `slices/<slice_id>/prompt.txt`, its
     `slices/<slice_id>/render_manifest.json`, and its declared PNG paths.
   - The worker views each PNG directly, adopts the CV scaffold's exact `[left, top, right, bottom]`
     boxes, transcribes text verbatim (preserving Vietnamese diacritics, CJK, negative accounting
     parentheses, and stamps/logos), writes HTML `<table id='N-K'>` with unique page-prefixed
     cell IDs, and saves `page_(N-1).md`.
3. **Run deterministic QA sweep (per-slice OR full document up to 1,024 pages):**
   ```bash
   # Per-slice QA during extraction:
   $HOME/.claude/skills/.venv/bin/python3 <skill-dir>/scripts/step2.75_qa_sweep.py \
     --md-dir "<work-dir>/md" --manifest "<work-dir>/native_manifest.json" \
     --slice-id "<slice-id>" --report "<work-dir>/qa_<slice-id>.json" --soft-policy reject

   # Full-document QA before merge:
   $HOME/.claude/skills/.venv/bin/python3 <skill-dir>/scripts/step2.75_qa_sweep.py \
     --md-dir "<work-dir>/md" --manifest "<work-dir>/native_manifest.json" \
     --report "<work-dir>/qa_report.json" --soft-policy reject
   ```
   Exit `0` = PASS. Exit `1` = HARD failure (missing `VISION_SOURCE` sha256, inverted/out-of-range
   box, Markdown `|---|` table, missing/duplicate/wrong-page `<table id>`/`<td id>`): delete and
   retry only the failed slice (max 3 attempts). Exit `2` = SOFT issue only (e.g. missing figure
   ontology or large unannotated graphic blob): repair or opt into `--soft-policy allow-with-warning`.
4. **Merge in a single pass with CV cell/line binding and atomic commit:**
   ```bash
   $HOME/.claude/skills/.venv/bin/python3 <skill-dir>/scripts/step3_merge.py \
     --name "<output-stem>" --md-dir "<work-dir>/md" \
     --manifest "<work-dir>/native_manifest.json" \
     --scaffold-dir "<work-dir>/scaffolds" \
     --output-dir "<output-dir>" [--export-v2]
   ```

### Route B — Headless Gated Batch (outside interactive sessions & `run-folder.sh`)

For unattended CLI extraction without an interactive session:
- Single PDF: run `prepare_slice_job.py`, then `vertex_gate_vision.py --manifest <manifest>`
  (filters Gemini thinking parts, verifies `finishReason == STOP`, compresses >14 MiB PNGs for
  Vertex inline limits, and stops cleanly with exit `2` on HTTP `423`/`429`/`400`/`403`), then
  run Steps 3 and 4 above.
- Folder / systemd cgroup batch: run `run-folder.sh --folder <dir>` or `--file <doc.pdf>`. The
  supervisor runs prepare → render + CV scaffold → `vertex_gate_vision.py` (sequential inside
  cgroup sandbox) → QA → merge atomically. Consult `references/safety-and-batch.md` first.

## Constraints and known failure modes

- **Axis swap:** Vision models sometimes emit `[ymin, xmin, ymax, xmax]`. Verify against the CV
  scaffold; QA and Merge share one strict parser (`lib/ade_grounding.py`) rejecting inverted or
  degenerate boxes.
- **Borderless & shaded tables (financial statements):** CV detects multi-column borderless
  tables via pixel-exact vertical ink gutters (`grid_type: "borderless"`) and aligns wrapped
  HTML rows monotonically to text lines during merge.
- **Watermarks & colored overlays:** BGR/HSV filtering strips faint gray watermarks from visual
  blobs and isolates colored arrows (e.g. Phi Tinh) from the neutral table grid while flagging
  `DIAGONAL_OVERLAY_DETECTED` so both HTML `<table>` and `<:: [DIAGRAM] ... : figure ::>` emit.
- **Hybrid digital+image PDFs & over-inked scans:** Large un-OCRed embedded images (>= 15% page
  area) are automatically OCRed and merged with native text; severely smudged scans fall back to
  ink-projection line boxes.

## Routing

- Read `references/ade-contract.md` when designing or auditing ADE chunk types, HTML table
  cell grounding, Vietnamese/CJK fidelity rules, or LandingAI Gen1/Gen2 OpenAPI schema mapping.
- Read `references/safety-and-batch.md` when handling PDFs > 200 MB or > 250 pages, configuring
  systemd/cgroup caps, operating `vertex-gate`, or resuming/pruning failed checkpoints.

## Done when

1. Every target page has a `VISION_SOURCE`-verified `page_(N-1).md` passing
   `scripts/step2.75_qa_sweep.py` (`PASS`, or `PASS_WITH_WARNINGS` only if explicitly allowed).
2. `scripts/step3_merge.py` exits `0`, passes `validate_json_stream` with zero `VISION_SOURCE`
   leakage, and atomically commits `<name>.json`, `<name>.provenance.json` (with zero `null`
   policy fields), and `<name>.ade_v2.json` when `--export-v2` is set.
3. Every HTML table and `<td>`/`<th>` cell carries non-null `bbox`/`box` and `position`
   coordinates in `grounding`.
4. Completion report cites exact output paths, page/chunk/cell counts, QA status, and any
   remaining gaps honestly.
