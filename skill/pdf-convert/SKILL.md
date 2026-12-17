---
name: pdf-convert
description: >-
  Convert PDFs (especially scanned books, complex tables, diagrams, and Vietnamese/CJK layouts)
  to LandingAI-grade Visually Grounded Markdown and ADE JSON with normalized block, table-cell,
  and line-level bounding boxes using Antigravity's native Google AI Pro/Ultra quota pool.
  Use when OCR-ing a PDF, converting a large 800+ page book or 50-100 book folder with dynamic
  model routing, or checking/resuming a pdf-convert batch. Not for plain TXT/DOCX/EPUB format
  conversion without coordinate grounding (use convert-doc) or editing Office files (use officecli).
when_to_use: >-
  Use when the user asks to OCR a PDF, convert a large PDF or whole folder of PDF books to
  visually grounded Markdown or LandingAI-style ADE JSON with bounding boxes, extract complex
  tables/horoscope grids/diagrams with coordinates, or check/resume a pdf-convert batch.
compatibility: >-
  Linux (x86_64/arm64) inside interactive Antigravity (`agy`). Requires Python 3.10+ venv
  ($HOME/.claude/skills/.venv/bin/python3) with scripts/requirements.txt installed (PyMuPDF,
  OpenCV, RapidOCR, Pillow, pypdf). Zero external API keys or Vertex AI calls.
metadata:
  version: "4.1.0"
  landingai_standard: "dpt-3 / OpenAPI v1.1.0"
  landingai_checked: "2026-11-29"
---

# PDF Convert v4.1 — Agy-Native Dynamic Routing & LandingAI Gen2 ADE Pipeline

Convert single PDFs, massive 800+ page books, or entire folders of 50–100 PDFs into verbatim,
visually grounded Markdown (`<book>.md`) and **LandingAI's latest Gen2 (`dpt-3` / OpenAPI v1.1.0)
hierarchical ADE JSON** (`<book>.json`, plus `<book>.provenance.json` and optional `--export-v1`
legacy flat sidecar). Runs **100% inside interactive `agy` on your Google AI Pro / AI Ultra quota
pool** — zero external APIs, zero Vertex AI, zero hardcoded model IDs, and `O(1)` temporary
RAM/disk hygiene.

## Activation boundary

- **Owns:** Scanned, hybrid, or digital complex-layout PDF extraction to grounded Markdown +
  ADE JSON (normalized `[left, top, right, bottom]` coordinates on blocks, every HTML table
  cell, and text lines), visual ontology (`figure`, `marginalia`, `attestation`, `logo`,
  `scan_code`, `card`), per-page OpenCV complexity routing, lossless auto-splitting & streaming
  stitching for large books, and resumable multi-book folder batches inside `agy`.
- **Hand off:**
  - Plain TXT/DOCX/EPUB/MD conversion or chapter splitting without spatial grounding → `convert-doc`.
  - Editing or creating `.docx`, `.xlsx`, `.pptx` files → `officecli` / `officecli-docx`.
  - Text-only EPUB/DOCX with embedded figures → legacy route (`scripts/step1_docling_parse.py` + `scripts/step1_7_epub_route.py`).

## Unified Flags

Accept all requests under one `/pdf-convert` surface:

| Flag | Default | Meaning |
|---|---|---|
| `--file <pdf>` (or positional path) | — | Convert one PDF (auto-splits & stitches if `> --max-pages-per-part`) |
| `--folder <dir>` | — | Convert every PDF in a folder sequentially (isolates corrupt PDFs) |
| `--repair <existing.json>` | — | Surgical page-level repair: audit existing JSON vs `--file <pdf>`, salvage healthy pages (`0` tokens), re-OCR ONLY defective/missing pages |
| `--overwrite-target <out.json>` | `<existing.json>` | Exact final `.json` path to overwrite in place during `--repair` (also writes sibling `.md` + `.provenance.json`) |
| `--output <dir>` | `<target>/pdf-convert-output` | Destination directory for unified `<book>.json`, `<book>.md` & `.provenance.json` |
| `--state-root <dir>` | `~/.local/state/pdf-convert-agy` | Private durable checkpoint dir (must NOT overlap `--output` or `brain/`) |
| `--recursive` / `--order size-asc\|name` | `false` / `size-asc` | Recurse subfolders; smallest-first finishes quick books early |
| `--max-pages-per-part N` | `200` | Lossless split threshold for huge books (stitched back into 1 JSON) |
| `--max-pages N` / `--max-books N` | `0` (all) | Session cap to preserve `agy` quota for other work; re-run to resume |
| `--all-neon` (`--heavy-only`) | `true` (recommended) | Prioritize `Gemini 4 Neon (Medium)` on every page (recommended for scans, tables, diagrams, Huyền Học books); use `--allow-fast-routing` to opt into `fast_vision` on simple digital prose |
| `--export-v1` | `false` | Also emit legacy Gen1 flat `<book>.ade_v1.json` sidecar (default `<book>.json` is already latest LandingAI Gen2 `dpt-3` / OpenAPI v1.1.0) |
| `--dry-run` / `--status` / `--retry-failed` | — | Preview plan (0 quota), print live `HEALTH:` & temp MB, or retry failed PDFs |
| `--no-swarm` | `false` | Use `run_workflow` (`agy_pdf_workflow.py`) instead of exact-effort micro-workers |

## Authority and safety boundaries

- **100% interactive `agy` quota pool only:** Never call Vertex AI, Gemini external APIs,
  LandingAI APIs, or read Google OAuth/key files during conversion. Never use `gemini -p`.
  Headless `agy -p "/pdf-convert ..."` is allowed since the owner's rule of 2026-12-02
  (Antigravity Terms section 6) when the owner assigns the job, e.g. Hermes supervising it:
  run the unmodified `~/.local/bin/agy`, always pass `--model`, and add
  `--dangerously-skip-permissions --sandbox` because headless mode cannot ask for permissions
  (verified 2026-12-10: 1-page `--file` run finished in 43 s). Never reuse agy's OAuth token
  elsewhere or use agy as a raw model backend for another agent.
- **Dynamic live model discovery (zero hardcoded model IDs):** Always discover available `agy`
  models and live `quota_remaining` at session start via `swarm(action="models", all=True)`
  (explicitly authorized by this skill) and resolve roles through `scripts/lib/model_selector.py`.
- **100% Pure Gemini Vision OCR (zero external OCR tools):** Never run `RapidOCR` or weak external
  OCR engines during `/pdf-convert` conversion, QA, or repair. OpenCV (`lib/cv_grounding.py`,
  `use_ocr=False`) computes **pure geometric pixel coordinates** (ruled table grids, merged cells,
  diagonal overlays, visual blobs, horizontal ink-band boxes) without injecting noisy OCR text hints;
  Gemini Vision transcribes 100% of text, Vietnamese/Hán-Nôm diacritics, tables, and diagrams directly
  from crisp 250-DPI PNGs.
- **Mandatory pre-OCR vertical split for 2-page spread scans (`scan gộp 2 trang` / 2-up spreads):**
  Never run Vision OCR directly on an unsplit 2-page spread (prevents Gemini Neon from cross-reading
  left/right facing pages or columns). Before `plan`/`next-slice`, inspect post-rotation page aspect
  ratios on a staged local copy (never mutating the original source PDF): losslessly split every
  2-up spread page (`width > height` facing pages) vertically along the center gutter into two single
  pages in true reading order (**Left → Right** for LTR horizontal Vietnamese/English/modern CJK;
  **Right → Left** for vertical RTL `豎排` Traditional Chinese/Hán-Nôm), while keeping single-page
  portrait covers/inserts unsplit.
- **Neon-first prioritization & empirically verified effort defaults (Google `thinking_level` + OmniDocBench + 2026-11-29 5-page benchmark):**
  - **Primary (`heavy_vision` — default for all scanned, tabular, diagram, and Huyền Học pages):**
    **`Gemini 4 Neon (Medium)`** (`medium` effort) — matches `Neon High` verbatim on 12-palace Tử Vi
    grids (`13/13` cells), Tam Phương diagonal diagrams (`0.9846` == `0.9846`), and 65-cell tables
    (`4,842` vs `4,849` chars = `99.86%`), avoids `Low`'s ~500-char table drops and `High`/`XHigh`'s
    overthinking/thought-leak risk, at **2.85× speed (`46.4s/page` vs `132.4s/page`)** and `1/3` quota cost.
  - **Automatic QA-Retry Escalation (`escalated_heavy_vision`):** When any complex diagram/table page
    fails QA once (`heavy_attempt >= 1`) on `Neon Medium`, escalate that slice to **`Gemini 4 Neon (High)`**
    (or pass `--heavy-effort high` explicitly for pure diagram volumes). Never auto-pick `XHigh` (`>255s/p`).
  - **Opt-in `fast_vision` (`--allow-fast-routing`):** Only for clean single-column digital Unicode PDFs
    with zero tables/diagrams (`Gemini 4 Hydrogen (Low)`, `150 DPI`).
- **Strict `O(1)` RAM & disk hygiene:** Never render a whole book of PNGs up front. Render and
  hold at most **one slice (`1–4` pages)** under `<state-root>/active-slice/`; `commit-slice`
  deletes slice PNGs immediately after QA promotion, deletes part intermediates upon part merge,
  and deletes split/staged files immediately once the final unified `<book>.json` is verified.
- **Never write workspace files inside `brain/`:** Always keep `--state-root` under
  `~/.local/state/pdf-convert-agy` (or a private non-`brain/` directory) so workers have clean
  read/write access.

## Workflow

Use `$HOME/.claude/skills/.venv/bin/python3` when present (`scripts/requirements.txt`), otherwise
fall back to `python3` (e.g. portable or Gemini Web Task sandboxes). Resolve `<skill-dir>` to this
skill directory.

1. **Handle `--status` or `--dry-run` immediately (0 quota):**
   ```bash
   $HOME/.claude/skills/.venv/bin/python3 <skill-dir>/scripts/agy_batch_cli.py status \
     --state-root "<state-root>"
   # or
   $HOME/.claude/skills/.venv/bin/python3 <skill-dir>/scripts/agy_batch_cli.py plan \
     (--folder "<dir>" | --file "<pdf>") --output-dir "<out>" --state-root "<state-root>" --dry-run
   ```
2. **Initialize / refresh durable batch plan (0 quota):**
   Run `agy_batch_cli.py plan` (without `--dry-run`, forwarding `--max-pages-per-part`,
   `--order`, `--recursive`, `--export-v1`, `--all-neon`, `--retry-failed`). Corrupt/unreadable
   PDFs are isolated automatically; already-verified books (`100%` exact page parity) are skipped.
2b. **Surgical Page-Level Repair Mode (`--repair <existing.json>`):**
   When repairing an existing incomplete/broken JSON (Gen1 0-based/1-based, multi-part `[phần 1-N]`,
   or Gen2 `structure`), initialize repair instead of `plan`:
   ```bash
   $HOME/.claude/skills/.venv/bin/python3 <skill-dir>/scripts/agy_batch_cli.py repair \
     --file "<source.pdf>" --existing-json "<broken.json>" \
     [--overwrite-target "<target.json>"] --state-root "<state-root>" [--dry-run]
   ```
   All healthy pages are salvaged directly into `part-work/` (`0` LLM tokens) and ONLY defective/missing
   pages are queued on `heavy_vision` (250 DPI). Then continue straight to Steps 3–4 (`next-slice` →
   OCR → `commit-slice` or `--no-swarm` `agy_pdf_workflow.py`) to splice and overwrite `<target.json>` in place.
   *(If a caller already ran `repair` on `--state-root` before invoking `/pdf-convert`, skip Steps 1–2b and proceed directly to Steps 3–4.)*
3. **Discover live `agy` models & quotas (unless `--no-swarm`):**
   - Call `swarm(action="models", all=True)` and save the JSON response to `<state-root>/live_models.json`.
   - Run `scripts/lib/model_selector.py --catalog-json "<state-root>/live_models.json" --heavy-only`
     (omit `--heavy-only` only when `--allow-fast-routing` is explicitly requested) to dynamically
     resolve `heavy_vision.slug` (`gemini-4-neon-medium`) and `escalated_heavy_vision.slug`
     (`gemini-4-neon-high` for QA retries with `heavy_attempt >= 1`). If `quota_status == "exhausted"`
     (exit `75`), stop cleanly and show `quota_resets` + the exact resume command.
4. **Process homogeneous slices sequentially with `O(1)` cleanup:**
   - **Default Engine (Recycled Micro-Workers — exact discovered model + effort):**
     Loop until `next-slice` returns `status: "done"` or `"limit_reached"`:
     a. Call `agy_batch_cli.py next-slice --state-root "<state-root>" [--max-pages N] [--max-books N] --pages-done-this-run K --books-done-this-run B`.
        It renders ONLY `1–4` homogeneous pages (`150 DPI` for clean `pdf_native` prose, `250 DPI`
        for scans/tables), runs `cv_grounding.py` + `lib/page_router.py`, and outputs `role`,
        `prompt_path`, `render_manifest`, `png_paths`, and `md_dir`.
     b. Assign the slice to a pinned short-lived worker (`heavy-ocr` pinned to `heavy_vision.slug`
        or `fast-ocr` pinned to `fast_vision.slug`). **Recycle (`kill` and re-`add`) each worker
        every 10 slices or after every completed part/book** so conversation context and board
        overhead never grow unbounded!
     c. Run `agy_batch_cli.py commit-slice --state-root "<state-root>" --slice-dir "<slice_dir>" --model-used "<slug>"`.
        It runs `step2.75_qa_sweep.py`, salvages valid pages, escalates any QA-failed `fast_vision`
        page to `heavy_vision`, **deletes `active-slice/` PNGs immediately**, merges completed
        parts (`step3_merge.py`), stream-stitches completed multi-part books (`part_stitcher.py`),
        emits `<book>.json` + `<book>.md` + `<book>.provenance.json`, and **deletes split/part/stage
        temps immediately (`temp_bytes == 0`)**. On recoverable page failure (`book_failed`), it wipes
        heavy binary temps (`active-slice/`, `stage/`, `split-work/`) while preserving completed parts
        & promoted pages in `part-work/` so `--retry-failed` only re-OCRs failed pages.
     d. **Multi-book scaling (`> 5` books):** To keep Coordinator conversation context compact across
        large folders, either prefer `--no-swarm` (`agy_pdf_workflow.py` runs the loop in Python with
        `0` coordinator tokens per slice and direct subprocess CLI calls with no 10-second timeout) OR
        cap each Swarm turn via `--max-books 1` / `--max-pages` / per-book subagent delegation.
     e. When the batch ends or pauses on quota/limit, `kill` any active OCR workers and run
        `agy_batch_cli.py status --state-root "<state-root>"`.
   - **Lightweight & Large-Folder `--no-swarm` Engine (`run_workflow`):**
     Remind the user to set `/effort medium` if currently on `XHigh`, then invoke
     `run_workflow(ScriptPath="<skill-dir>/scripts/agy_pdf_workflow.py", Args={"state_root": ..., "max_pages": ..., "max_books": ..., "all_neon": ...})`.
     Every slice runs in a single-use disposable `await agent(...)` with `0` coordinator tokens per
     slice and direct subprocess CLI execution (no 10s `run_command` backgrounding timeout).
   - **Standalone / Gemini Web Task Fallback (when `swarm` and `run_workflow` are unavailable):**
     Skip step 3 and process slices directly with your active vision model in the same loop:
     call `agy_batch_cli.py next-slice` (using `python3`), inspect the 1–4 rendered PNGs and
     `prompt.txt` directly, write each `page_<page_id>.md` per `scripts/ade_prompt_vision.txt`,
     and run `agy_batch_cli.py commit-slice` (pure stdlib QA/merge/stitch + immediate PNG wipe).

## Routing

- Read `references/ade-contract.md` when auditing ADE chunk types, HTML table cell grounding,
  Vietnamese/CJK fidelity rules, or LandingAI Gen1/Gen2 OpenAPI schema mapping.
- Read `references/safety-and-batch.md` for `agy` quota-pool hygiene, dynamic model resolution
  details, `O(1)` temp cleanup guarantees, FUSE staging, and resuming multi-day batches.

## Done when

1. Every readable target book achieves exact **100% page parity (`page_count == source_pages`)** with
   zero dropped/empty/truncated/thought-leaked pages, `VISION_SOURCE`-checked pages passing all
   zero-omission hard-gates in `step2.75_qa_sweep.py`, and zero `VISION_SOURCE` leakage in `<book>.json`.
2. Final `<book>.json` (LandingAI Gen2 `structure`) + `<book>.md` (byte-identical to `json["markdown"]`)
   + `<book>.provenance.json` (+ `<book>.ade_v1.json` when `--export-v1`) pass syntax & cell-bbox validation.
3. `agy_batch_cli.py status` reports `temp_bytes == 0` (`0.00 MB` leftover temp files) and
   `HEALTH: DONE` (or explicitly lists isolated corrupt PDFs / `PAUSED_LIMIT` resume command).
