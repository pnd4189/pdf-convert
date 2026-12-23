# Safety, Dynamic Agy Routing, Large-File Splitting & Multi-Book Hygiene

Consult this reference when operating `/pdf-convert` on large PDFs (`>200` pages / `>200 MB`),
multi-book folders (`10–100+` books), FUSE/Google Drive mounts, or resuming after `agy` quota windows.

## 1. Zero External APIs & Account Safety

- Tier 2 pages are read by the model of the agent that runs the skill: Gemini **inside the unmodified `agy`**
  (Google AI Pro / AI Ultra quota), Claude in Claude Code, GPT in Codex. Tier 0 and the optional Tier 1 run on the machine itself.
- External APIs (Vertex AI, AI Studio API keys, LandingAI production calls) and `gemini -p`
  are permanently removed. Headless `agy -p "/pdf-convert ..."` is allowed since the owner's rule
  of 2026-12-02 (replacing the interactive-only rule of 2026-11-17) for jobs the owner assigns,
  with `--model`, `--dangerously-skip-permissions --sandbox` and the unmodified `agy`.
- `run-folder.sh` exposes only local deterministic helpers (`status`, `plan`, `prune`) and refuses
  headless conversion.

## 2. Dynamic Model Discovery (`scripts/lib/model_selector.py`)

Never hardcode a model slug. At session start:
1. Call `swarm(action="models", all=True)` to inspect live slugs, display names, `quota_remaining`,
   and `quota_resets`.
2. Pass the saved JSON into `scripts/lib/model_selector.py --catalog-json <path>`:
   - Excludes non-vision / TTS / image-gen / orchestrator / embedding slugs automatically.
   - Filters out models with `quota_remaining < 5%` (`--min-quota-pct`).
   - Ranks eligible Gemini vision models by **generation** (`gemini-5` > `gemini-4` > `gemini-3.8`),
     then **role tier** (`heavy_vision`: mid-frontier Neon-class > newer unknown Gemini > weekly
     frontier Carbon/Argon > fast; `fast_vision`: high-throughput Hydrogen/Flash-class > mid-frontier),
     then **empirically benchmarked effort** (`heavy_effort="medium"`, `fast_effort="low"`, never
     auto-picking `xhigh`).
   - Returns exit code `75` with `quota_status: "exhausted"` and `quota_resets` when the entire
     Gemini pool is depleted so the orchestrator pauses cleanly.

## 3. Per-Page Routing (`scripts/lib/local_tier_runner.py`, `scripts/lib/cv_grounding.py`, `scripts/lib/page_router.py`)

The local pass (`local-pass`, or the first `next-slice` of a book) promotes the pages Tier 0 and Tier 1 can
read and writes the reason for every page to `<state-root>/routing-audit/<doc_key>.json`, which is deleted
when the book completes. The rest of this section is Tier 2. Set `PDF_HYBRID_LOCAL=0` to skip the local pass.

Before calling any model, `agy_batch_cli.py next-slice` runs `lib/cv_grounding.py` locally (`use_ocr=False`,
**zero RapidOCR / zero external OCR calls**, `0` LLM tokens) to compute pure pixel coordinates and route pages:
- **The vision model reads the pixels:** Scanned/image pages and PDFs with corrupt/TCVN3 embedded fonts receive
  pure OpenCV ink-projection bounding boxes (`ink_projection_fallback`) with NO external OCR text hints in
  the prompt, automatically routing **100% of scanned pages, tables, diagrams, stamps, and multi-column layouts**
  to **`heavy_vision` (`Gemini 4 Neon (Medium)`, `250 DPI`, `1–2` pages/slice)**.
- **Automatic `Neon Medium` -> `Neon High` escalation:** If a complex diagram/table page fails QA on
  `Neon Medium`, `next-slice` increments `heavy_attempt >= 1` so the orchestrator routes that retry to
  `escalated_heavy_vision` (`Gemini 4 Neon (High)`).
- **Opt-in `fast_vision` (`--allow-fast-routing`):** Clean single-column native-Unicode digital PDFs
  (`text_source == "pdf_native"`, 0 images/drawings/tables) may opt into `150 DPI` `fast_vision`; pass
  `--all-neon` / `--heavy-only` (recommended default) to keep every page on `Gemini 4 Neon`.
- **Homogeneous slices & salvage:** `group_homogeneous_slices()` never mixes roles/DPIs; if any page fails
  `step2.75_qa_sweep.py`, valid sibling pages are salvaged immediately and only failing pages retry.

## 4. `O(1)` RAM & Disk Hygiene (`scripts/agy_batch_cli.py` + `scripts/lib/part_stitcher.py`)

State layout under `--state-root` (default `~/.local/state/pdf-convert-agy`, mode `0700`,
non-overlapping with `--output` and outside `brain/` because cross-conversation sandboxes deny writes into another conversation's `brain/` directory):
- `batch-state.json` — atomic book/part ledger (`< 1 MB` even for 500 books).
- `active-slice/` — at most ONE active slice (`1–4` PNGs); **wiped on every `commit-slice` and swept on every `next-slice`**.
- `stage/` — at most ONE locally copied FUSE/rclone PDF; **deleted immediately upon book completion or failure**.
- `presplit/<doc_key>.pdf` — private copy with 2-up spreads split into single pages; deleted on book completion
  or failure and rebuilt by the next `plan`. `repair` rebuilds it too when the existing JSON has more pages
  than the source PDF.
- `local-tmp-slice/` — the one page the local pass is working on; wiped after every page.
- `split-work/<doc_key>/` — lossless `<= 200`-page split PDFs on durable disk (never `tmpfs`),
  reused verbatim across restarts for stable checkpoints; each part PDF is deleted as soon as that
  part merges, and the directory is wiped on book completion or failure.
- `part-work/<doc_key>/part-NNNN/` — canonical `pages/` & `scaffolds/` deleted right after each
  part merges; entire `<doc_key>` directory deleted right after verified book stitch (`temp_bytes == 0`).
  On a recoverable `book_failed` (e.g., one page failing QA 3 times on `heavy_vision`), heavy binaries
  (`active-slice/`, `stage/`, `split-work/`) are deleted immediately while completed part JSONs and
  promoted page `.md`s in `part-work/<doc_key>/` are preserved so `--retry-failed` only re-runs failed pages.
- Default outputs per completed book: `<book>.json` (LandingAI Gen2 `dpt-3`), `<book>.md` (standalone
  verbatim grounded Markdown matching `json["markdown"]`), and `<book>.provenance.json` (plus optional
  `<book>.ade_v1.json` with `--export-v1`). Result after completing all books: `temp_bytes == 0`.

## 5. Worker Recycling & Quota-Safe Multi-Day Resuming

- **Recycle micro-workers every 10 slices or per part/book:** `kill` the active `fast-ocr` /
  `heavy-ocr` worker and spawn a fresh one so context and swarm board history never inflate quota.
- **Use `--max-pages` (e.g. `100–200`) on large folders** if you want to keep AI Pro quota headroom
  for coding in the same 5-hour window; when `status` reports `PAUSED_LIMIT` or `PAUSED_QUOTA`,
  re-running the exact same `/pdf-convert` command resumes from the exact next unfinished page.
- **Large multi-book folders (`> 5` books):** Prefer `--no-swarm` (`agy_pdf_workflow.py`, which runs
  the orchestration loop in Python with `0` coordinator tokens/slice and direct subprocess CLI calls
  immune to the 10-second `run_command` ceiling) OR bound Swarm turns via `--max-books 1` /
  `--max-pages` / per-book subagent delegation so Coordinator conversation history never bloats.
- **Fault isolation & non-destructive retry:** corrupt/unreadable PDFs or pages failing QA 3 times
  on `heavy_vision` are isolated as `failed`, their heavy binary temps (`active-slice/`, `stage/`,
  `split-work/`) are deleted, and remaining books in the folder continue. Already-completed parts and
  promoted pages in `part-work/` are preserved so `--retry-failed` resumes directly at the failed
  page(s) instead of re-OCR-ing the whole book (pass `mark-failed --purge` to wipe `part-work/`).

## 6. Zero-Omission QA Hard-Gates & Surgical Repair (`agy_batch_cli.py repair`)

- **Strict 100% page parity & zero-omission QA (`step2.75_qa_sweep.py` + `part_stitcher.py`):**
  Every promoted page must pass deterministic hard-gates blocking:
  1. `FALSE_BLANK_PAGE`: `<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->` emitted on a page where `cv_grounding` detected reliable text lines, ink bands, or a multi-cell ruled table.
  2. `MODEL_THOUGHT_LEAK`: leaked internal model chain-of-thought or system-prompt text (`>thought`, `.ểm-thought`, `CRITICAL INSTRUCTION`, `I have received the image...`).
  3. `EMPTY_PAGE_CONTENT`: anchor-only empty pages with 0 visible body/table text and 0 visual ontology blocks.
  4. `OMITTED_SHORT_PAGE_TEXT`, `TRUNCATED_PAGE_TEXT`, and `OMITTED_BOTTOM_SECTION`: significant body or bottom-third truncation relative to the CV scaffold's reliable lines.
  5. `MISSING_RULED_TABLE`: multi-cell ruled tables (`>= 6` cells) detected by CV but omitted from HTML `<table>` output.
  6. Final single-part promote and multi-part `stitch_part_artifacts` enforce exact `total_pages == total_source_pages` (100% page parity, never silently passing 95% partial books).
- **Surgical page-level repair (`agy_batch_cli.py repair`):**
  Given `--file <source.pdf>` and `--existing-json <broken.json ...>` (Gen1 0-based/1-based,
  multi-part `[phần 1-M].json`, or Gen2 `structure`), `lib/page_repair.py` audits every page
  against the source PDF, salvages all healthy pages into `part-work/` with collision-free
  canonical IDs and validated bounding boxes (`0` LLM tokens), escalates ONLY defective/missing
  pages to `heavy_vision` (250 DPI), and splices/overwrites `--overwrite-target` atomically as
  LandingAI Gen2 `.json` + `.md` + `.provenance.json` (updating `_provenance/` sidecars and
  removing stale `.quality.json` when `_provenance/` exists).
