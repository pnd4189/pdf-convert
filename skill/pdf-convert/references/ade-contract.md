# ADE Contract & LandingAI Schema Reference

This reference defines the exact Markdown, ontology, coordinate, and JSON contracts used by
`/pdf-convert` v4.1.0, calibrated directly against **LandingAI ADE Gen2 (`dpt-3` / `/v2/parse`
OpenAPI v1.1.0)** and live `dpt-2`, `dpt-3-pro`, and `dpt-3-verity` outputs.

## 0. LandingAI Version Baseline & Monthly Check

- **Tracked Standard:** LandingAI ADE Gen2 (`dpt-3` / `/v2/parse` OpenAPI `v1.1.0`)
- **Last Checked:** `2026-11-29` (`https://docs.landing.ai/`)
- **Update Cadence:** Check `https://docs.landing.ai/` once per month (automated monthly reminder)
  for any newer DPT model generation, OpenAPI version, chunk/ontology type, or grounding schema
  change, and upgrade `lib/ade_grounding.py`, `ade_prompt_vision.txt`, and this contract to keep
  the default `<book>.json` aligned with LandingAI's latest standard.

## 1. Two-stage LandingAI-parity architecture

1. **CV Layout & Grid Scaffold (`scripts/lib/cv_grounding.py`)**:
   - **Digital & hybrid PDFs (`>= 30` native chars/page):** extracts native line boxes via PyMuPDF
     and automatically runs cropped RapidOCR on any large embedded image (`>= 15%` page area)
     that lacks native text inside its bounding box (`text_source: "pdf_hybrid"`).
   - **Scanned PDFs:** runs RapidOCR (bounded 1600px scale); on severely over-inked scans where
     OCR yields `<= 3` lines despite high ink density (`> 8%`), recovers exact line bands via
     ink-projection fallback (`text_source: "ink_projection_fallback"`).
   - **BGR/HSV separation:** excludes faint gray watermarks (`gray >= 180, S < 55`) from visual
     blobs, isolates neutral-ink table grids (`S < 60, gray < 215`) from colored overlays
     (`S >= 60, V < 235`), and detects diagonal lines, interior crossing arrows, and chromatic
     overlays (`has_diagonal_overlay`).
   - **Ruled tables:** fixed stroke-scale double-rule clustering (`<= 22 px`, never collapsing
     >=22-row financial tables), rectangular Union-Find cell decomposition (prevents L-shaped
     overlap), and single-box decorative page-frame rejection.
   - **Borderless & shaded tables:** detects multi-column financial and shaded-row tables via
     pixel-clean vertical ink gutters (ignoring single-span title rows) with non-uniform column
     edges while guarding against 2-column academic prose.
   - **Reading order:** column-aware block clustering (`h_gap <= 0.025`) with conservative
     marginalia detection (`y <= 0.065` or `y >= 0.905`, plus short isolated footer lines in
     `[0.87, 0.905)`).
2. **Pure-Python ADE Grounding Contract (`scripts/lib/ade_grounding.py`)**:
   - Zero `cv2`/`numpy` dependencies so QA and merge never silently degrade.
   - Single shared `parse_normalized_box()` and prefix/suffix ontology parser used by both
     `step2.75_qa_sweep.py` and `step3_merge.py`.
   - Exact cell binding with axis-length coherence guards (never binds an explicit `table_box`
     with IoU < 0.25 to another table; never mixes CV `row_edges` with proportional slicing;
     monotonically aligns wrapped HTML rows to CV text lines on borderless tables).
3. **Single-Pass Atomic Merge (`scripts/step3_merge.py`)**:
   - Pre-indexes `render_manifest.json` once and processes each page exactly once into bounded
     temporary fragments before assembling `<name>.json`.
   - Emits an internal Gen1 part artifact plus `<name>.ade_v2.json`; `agy_batch_cli.py` then
     promotes the Gen2 structure as the public `<book>.json` (Gen1 kept only with `--export-v1`).

## 2. Page Markdown syntax (`page_<zero_based>.md`)

- Line 1 (mandatory render binding):
  `<!-- VISION_SOURCE: <abs-png-path> sha256=<64-hex> -->`
- Blank page (verified): line 1 followed ONLY by `<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->` (no other
  non-comment content permitted).
- Anchor before every semantic block:
  `<a id='N-K' box='[left, top, right, bottom]'></a>`
  - `N` = zero-based page index (`source_page - 1`).
  - `K` = unique page-scoped suffix: non-negative integer without leading zeros (`0`, `1`, ...)
    or structured lowercase identifier starting with a letter (`t1-r0-c0`).
  - Every ID across anchors, `<table>`, and `<td>`/`<th>` must share prefix `{N}-` and be unique
    on page `N`.
  - `box` = `[left, top, right, bottom]` in `[0.0, 1.0]` with `right - left >= 0.002` and
    `bottom - top >= 0.002`.

## 3. Expanded Ontology

Both suffix (`<:: content : TYPE ::>`) and LandingAI prefix (`<:: TYPE: content ::>`) forms are
accepted by QA and merge:

| Semantic element | Markdown syntax | ADE v1 type | ADE v2 block type |
|---|---|---|---|
| Heading | `# ...` / `### ...` (<=3 lines) | `chunkHeading` | `text` |
| Body text / poetry / caption | Plain Markdown paragraphs | `chunkText` | `text` |
| Table / structured grid | `<table id='N-K'>...<td id='N-M'>...</td></table>` | `chunkTable` (+ `table`, `tableCell`) | `table` (+ `table_cell` children, no `atomic_grounding` on `table`) |
| Diagram / chart / illustration / photo | `<:: [DIAGRAM\|ILLUSTRATION\|CHART\|PHOTOGRAPH] [>=80 chars] : figure ::>` | `chunkFigure` | `figure` (`<figure type="...">`) |
| Running header / footer / page no | `<:: exact text : marginalia ::>` | `chunkMarginalia` | `marginalia` |
| Stamp / seal / signature | `<:: attestation: ... Status: ... Readable Text: ... : attestation ::>` | `chunkAttestation` | `attestation` |
| Logo | `<:: logo: ... : logo ::>` | `chunkLogo` | `logo` |
| QR / barcode | `<:: code value & type : scan_code ::>` | `chunkScanCode` | `scan_code` |
| ID / business card | `<:: card content : card ::>` | `chunkCard` | `card` |

## 4. Output JSON schemas

### Default: Latest LandingAI ADE Gen2 (`<name>.json`, `dpt-3` / OpenAPI v1.1.0)

Emitted by default for every single-part and stitched multi-part book:
- `markdown`: full document Markdown (boxes and `VISION_SOURCE` stripped).
- `metadata`: `source`, `page_count`, `output_markdown_chars`, `range_units: "unicode_codepoints"`, `schema_version: "ade_landing_ai_v2_structure"`, `total_chunks`, `grounded_elements`.
- `structure`: `{"type": "document", "children": [...]}` (no `id` on `document`).
- `page` nodes: `{"type": "page", "status": "ok", "grounding": {"page": 1-based, "box": {"xmin": 0.0, "ymin": 0.0, "xmax": 1.0, "ymax": 1.0}, "range": {"start", "end"}}, "children": [...]}` (no `id` on `page`; `range.start` excludes inter-page `"\n\n"`).
- `table` nodes carry `children` (`table_cell` nodes with `row`, `col`, `rowspan`, `colspan`, `box`, `range`) and omit `atomic_grounding`.
- Missing boxes serialize as `null`, never fabricated `[0, 0, 1, 1]`.
- `atomic_grounding` ranges are clamped cleanly within `[start, end]` after stripping ontology wrappers.

### Optional Legacy ADE Gen1 (`<name>.ade_v1.json`, `--export-v1`)

Flat Gen1 format (`metadata`, `top_level.full_markdown`, `split_level`, `chunk_level`, `grounding`, mirrored `grounding_map`, stream-validated by `lib/ade_stream_contract.py`) for compatibility with legacy pipelines.
