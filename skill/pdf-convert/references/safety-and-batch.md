# Safety, Dynamic Agy Routing, Large-File Splitting & Multi-Book Hygiene

Consult this reference when operating `/pdf-convert` v4.0 on large PDFs (`>200` pages / `>200 MB`),
multi-book folders (`10–100+` books), FUSE/Google Drive mounts, or resuming after `agy` quota windows.

## 1. Zero External APIs & Account Safety

- `/pdf-convert` v4.0 runs **100% natively inside interactive `agy`** on your Google AI Pro / AI Ultra
  quota pool.
- External APIs (Vertex AI, AI Studio API keys, LandingAI production calls) and headless
  `agy -p` / `gemini -p` invocations are permanently removed (consistent with `~/.local/bin/agy`'s
  interactive-only rule of 2026-11-17).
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

## 3. Per-Page CV Routing & Homogeneous Slicing (`scripts/lib/page_router.py`)

Before calling any model, `agy_batch_cli.py next-slice` runs `lib/cv_grounding.py` locally (`0` LLM tokens)
and classifies each page:
- **`heavy_vision` (currently `Gemini 4 Neon (Medium)`, `250 DPI`, `1–2` pages/slice):**
  triggered by ANY of:
  1. `>= 1` ruled or borderless table detected (`tables`),
  2. diagonal overlay (`has_diagonal_overlay`) or merged cell (`rowspan > 1` / `colspan > 1`),
  3. `>= 1` visual blob (diagram, figure, logo, red stamp/signature),
  4. degraded/smudged scan (`text_source in {"ink_projection_fallback", "none"}`) or median
     RapidOCR confidence `< 0.80`,
  5. multi-column parallel text layout,
  6. `--all-neon` flag or automatic QA-failure escalation from `fast_vision`.
- **`fast_vision` (currently `Gemini 4 Hydrogen (Low)`, `3–4` pages/slice):**
  clean single-column prose pages. Pure digital pages (`text_source == "pdf_native"`, 0 images/drawings)
  use the `150 DPI` fast-path to cut image context size and latency in half.
- **Homogeneous slices:** `group_homogeneous_slices()` never mixes `fast_vision` and `heavy_vision`
  pages in the same slice so clean prose pages never consume `heavy_vision` quota.
- **QA escalation:** if a `fast_vision` page fails `step2.75_qa_sweep.py`, valid sibling pages in
  the slice are salvaged immediately and ONLY the failing page is flagged `escalated_pages` for
  retry on `heavy_vision`.

## 4. `O(1)` RAM & Disk Hygiene (`scripts/agy_batch_cli.py` + `scripts/lib/part_stitcher.py`)

State layout under `--state-root` (default `~/.local/state/pdf-convert-agy`, mode `0700`,
non-overlapping with `--output` and outside `brain/` because cross-conversation sandboxes deny writes into another conversation's `brain/` directory):
- `batch-state.json` — atomic book/part ledger (`< 1 MB` even for 500 books).
- `active-slice/` — at most ONE active slice (`1–4` PNGs); **wiped on every `commit-slice` and swept on every `next-slice`**.
- `stage/` — at most ONE locally copied FUSE/rclone PDF; **deleted immediately upon book completion or failure**.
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
