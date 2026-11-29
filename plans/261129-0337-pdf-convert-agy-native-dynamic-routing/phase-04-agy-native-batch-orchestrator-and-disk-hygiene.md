---
phase: 4
title: "Phase 4: Agy-Native Batch Orchestrator and Disk Hygiene"
status: completed
priority: P1
effort: "3h"
dependencies: [2, 3]
---

# Phase 4: Agy-Native Batch Orchestrator and Disk Hygiene

## Context Links
- Plan overview: [plan.md](./plan.md)
- Phase 1 benchmark & engine decision: `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/261129-agy-model-effort-benchmark.md`
- Existing reusable modules:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/lib/part_stitcher.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/lib/cv_grounding.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/lib/batch_manifest.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/lib/atomic_state.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/step1.5_render_pages.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/step2.75_qa_sweep.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/step3_merge.py`

## Overview
Build the durable `O(1)` RAM/disk batch state machine (`scripts/agy_batch_cli.py`) and the `agy`-native workflow orchestrator (`scripts/agy_pdf_workflow.py`) that seamlessly handles 1 small PDF, 1 massive 800+ page book, or an entire folder of 50–100 books inside interactive `agy` — deleting temporary PNGs immediately after every slice and deleting split/part artifacts immediately after every stitched book so disk usage never accumulates.

## Key Insights
- Splitting responsibilities cleanly between a **deterministic Python state machine CLI** (`agy_batch_cli.py`) and a **thin `agy` workflow script** (`agy_pdf_workflow.py`) keeps every LLM turn tiny, disposable, and zero-bloat while making all checkpointing, FUSE staging, lossless splitting, QA verification, streaming stitching, and temp cleanup 100% unit-testable without mocking an LLM!
- Keeping at most **one active slice (`1–4` pages) of PNGs on disk at any time** guarantees constant memory and `< 50 MB` peak temporary disk usage for PNGs even across a 100-book (30,000+ page) folder.
- Per-page checkpoints (`resume.json` storing validated `page_<id>.md` hashes + escalation flags) + per-book state (`batch-state.json`) make hitting `agy`'s quota window or `--max-pages` cap completely lossless and 1-command resumable.

## Requirements
- [x] `scripts/agy_batch_cli.py` implements 5 atomic subcommands (zero LLM calls, zero Vertex, zero `agy -p`):
  1. `plan` (`--folder | --file`, `--output-dir`, `--state-root`, `--max-pages-per-part 200`, `--order size-asc|name`, `--recursive`, `--export-v2`, `--all-neon`, `--dry-run`): discovers PDFs, isolates unreadable/corrupt PDFs without failing the batch, skips already-verified complete books (`>=95%` coverage), prints JSON plan with page/part counts (and estimated fast/heavy split on sampled pages if requested).
  2. `next-slice` (`--state-root`, `--all-neon`, `--max-pages 0`, `--max-books 0`):
     - Checks `--max-pages` / `--max-books` session budgets and disk headroom (`>= 5 GiB` reserve).
     - Picks next pending book; stages FUSE/rclone PDF locally (1 book at a time); splits `> max_pages_per_part` losslessly via `part_stitcher.py` on durable disk (never `/run/user` tmpfs).
     - For the next unfinished part, scans pending page layouts via lightweight CV pre-pass (or per-window `1–4` page render + `cv_grounding.py` + `page_router.py`) to build **one homogeneous slice** (`1–2` pages for `heavy_vision`, `3–4` pages for `fast_vision`, `150 DPI` for clean `pdf_native` digital pages), writes `slice_dir/prompt.txt` + `slice_dir/render_manifest.json`, and emits JSON descriptor (`status: "slice" | "done" | "limit_reached" | "book_failed"`).
     - Any stale leftover `active-slice/` directory from an interrupted run is swept before creating the new slice so temp PNGs never pile up!
  3. `commit-slice` (`--state-root`, `--slice-dir`, `--model-used`):
     - Runs `step2.75_qa_sweep.py` on the slice's `md/` pages.
     - Promotes every valid page atomically to canonical `parts/<part_idx>/pages/page_<id>.md` + saves `scaffolds/page_<id>.scaffold.json` + updates `resume.json` (recording `role`, `model_used`).
     - For any `fast_vision` page that failed QA (missing/hard-issue/soft-reject), marks `escalated_pages.add(page_id)` so the very next `next-slice` retries ONLY that page on `heavy_vision`. If a `heavy_vision` page exceeds bounded retries (`3`), marks the book failed (isolated) so remaining books proceed.
     - **Immediately deletes `slice_dir` (including all PNGs!)** before returning.
     - If all pages of the current part are now complete: runs `step3_merge.py` -> verifies output -> **immediately deletes canonical `pages/` & `scaffolds/` for that part**.
     - If all parts of the current book are now complete: promotes single-part output OR runs `part_stitcher.py` streaming stitch (`>=95%` coverage check + `.provenance.json` + optional `.ade_v2.json`), marks book `complete`, and **immediately deletes `split-work/<doc_key>`, `part-outputs/<doc_key>`, and staged FUSE copy**!
  4. `mark-failed` (`--state-root`, `--doc-key`, `--reason`): records an isolated book failure (e.g., unrecoverable vision error), deletes its temporary slice/split/stage files, and lets the batch move on to the next book.
  5. `status` (`--state-root`, `--json`): prints books done/running/paused/failed/pending, current book/part page progress, `fast_vision` vs `heavy_vision` page counts, current temp directory size in MB (`temp_bytes`), and a single `HEALTH:` verdict (`DONE`, `PAUSED_LIMIT`, `PAUSED_QUOTA`, `RUNNING`, `DONE_WITH_FAILURES`, `IDLE`).
- [x] `scripts/agy_pdf_workflow.py` implements the `agy`-native orchestration loop (following the Phase 1 engine decision: `run_workflow` primary with disposable `await agent(...)` per slice, OR recycled micro-worker protocol if Phase 1 requires exact `(model, effort)` pinning):
  - Step 0: accepts resolved `(heavy_spec, fast_spec)` from `model_selector.py` and logs chosen models + efforts.
  - Loop: calls `agy_batch_cli.py next-slice` -> dispatches 1 fresh disposable vision worker with ONLY `slice_dir/prompt.txt`, `render_manifest.json`, and the 1–4 PNG paths -> validates strict `finish` JSON return -> calls `agy_batch_cli.py commit-slice`.
  - On quota exhaustion error from a worker: catches cleanly without marking the book failed, deletes active slice PNGs, leaves all previously promoted pages intact on disk, and prints exact resume command.
- [x] Retire obsolete Vertex-bound `scripts/batch_runner.py` (delete it cleanly once all non-Vertex helpers live in `agy_batch_cli.py`).

## Architecture
- Durable state layout under `--state-root` (default `~/.local/state/pdf-convert-agy`, mode `0700`, strictly non-overlapping with `--output-dir`):
  ```text
  <state-root>/
  ├── batch-state.json          # Atomic book/part ledger (< 1 MB even for 500 books)
  ├── active-slice/             # At most ONE slice of 1-4 PNGs; wiped after every commit-slice!
  ├── stage/                    # At most ONE staged FUSE/rclone PDF; deleted right after book commit!
  ├── split-work/<doc_key>/     # Temporary <=200p split PDFs; deleted right after book stitch!
  └── part-work/<doc_key>/      # Per-part canonical page_*.md & merged part JSON; deleted right after book stitch!
  ```
- Single-instance `fcntl.flock` on `<state-root>/.batch.lock` prevents two overlapping sessions from corrupting checkpoints.

## Related Code Files
- Create:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/agy_batch_cli.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/agy_pdf_workflow.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/test_agy_batch_cli.py`
- Delete:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/batch_runner.py`

## Implementation Steps
1. **Build `scripts/agy_batch_cli.py`:**
   - Migrate clean local utilities from `batch_runner.py` (`_is_fuse_or_network_path`, `_stage_source_if_needed`, `_discover_pdfs`, `_book_output_stem`, `_promote_single_part_output`, `_verified_book_complete`).
   - Implement `plan`, `next-slice`, `commit-slice`, `mark-failed`, and `status` with atomic writes (`lib/atomic_state.py`), `fcntl.flock`, `part_stitcher.py` integration, `cv_grounding.py` + `page_router.py` homogeneous slicing, and strict post-slice/post-book temp directory cleanup.
   - Ensure `commit-slice` supports partial-slice salvage (if 2 of 3 pages in a slice pass QA and 1 fails, promote the 2 valid pages and escalate/retry only the 1 failing page!).
2. **Delete obsolete `scripts/batch_runner.py`** (and prune any leftover `batch_runner` imports in `tests/test_batch_runner_and_stitcher.py`, keeping only `part_stitcher` + `batch_manifest` tests there).
3. **Build `scripts/agy_pdf_workflow.py`:**
   - Write clean Python workflow script conforming to `/home/dung/.gemini/antigravity-cli/builtin/skills/run-workflow/SKILL.md` (`phase`, `log`, `agent`, `call_tool`, `args` dict).
   - Keep each slice agent single-use (`await agent(prompt, schema=SLICE_RESULT_SCHEMA, role=..., model=...)`) so its conversation context is freed immediately after returning.
   - Handle `ToolError` / quota errors gracefully so completed checkpoints are never corrupted and the exact resume command is surfaced to the user.
4. **Write comprehensive unit & integration tests in `tests/test_agy_batch_cli.py`:**
   - Multi-book folder test with: (a) 1 small 2-page PDF, (b) 1 large 5-page PDF with `--max-pages-per-part 2` (auto-split into 3 parts + stitched into 1 unified JSON + `.ade_v2.json` + `.provenance.json`), (c) 1 corrupt unreadable PDF isolated without blocking other books.
   - Test `fast_vision` QA failure -> automatic escalation of ONLY the failing page to `heavy_vision` on next `next-slice`, while already-valid sibling pages are salvaged and skipped.
   - Test `--max-pages 3` clean pause -> `status` shows `PAUSED_LIMIT` -> resume finishes remaining pages without redoing pages 1–3.
   - **Strict disk hygiene assertion:** after book completion, verify `active-slice/`, `split-work/`, `part-work/`, and `stage/` total size == **`0 bytes`**!
   - Test idempotent 2nd run skips 100% of completed books (`next-slice` immediately returns `status: "done"`).

## Todo
- [x] Implement `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/agy_batch_cli.py`
- [x] Delete `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/batch_runner.py` and clean stale test imports
- [x] Implement `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/agy_pdf_workflow.py`
- [x] Implement `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/test_agy_batch_cli.py`
- [x] Verify full `pytest` suite passes with `0` failures and `0` leftover temp bytes

## Success Criteria
- `$HOME/.claude/skills/.venv/bin/python3 -m pytest "/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/" -q` passes with `0` failures.
- `test_agy_batch_cli.py` proves `temp_bytes == 0` after multi-part book stitch, corrupt-PDF isolation, QA escalation, and exact resume.
- Zero `vertex-gate`, `aiplatform.googleapis.com`, or `agy -p` references anywhere in `agy_batch_cli.py` or `agy_pdf_workflow.py`.

## Risk Assessment
- **Risk:** If a 200-page part has to pre-scan all 200 pages with OpenCV before slice 1, initial startup could take ~30–60s and briefly use RAM.
  - **Mitigation:** Look ahead only a bounded window (e.g., next `8` unfinished pages) when forming each homogeneous slice, rendering at low-memory 1-page-at-a-time and immediately freeing Pixmaps (`del pix`) -> startup latency `< 3s` and peak RAM `< 300 MB`!
- **Risk:** `run_workflow` script is interrupted mid-slice by quota exhaustion or user Ctrl+C.
  - **Mitigation:** `next-slice` sweeps any stale `active-slice/` on next run, and `commit-slice` writes canonical pages + `resume.json` atomically (`fsync` + `os.replace`), so zero partial files survive.

## Security Considerations
- `--state-root` and `--output-dir` overlap rejected fail-closed; symlinks rejected on source PDFs, state ledgers, and output paths; all private state directories created `0700` and files `0600`.

## Next Steps
- Wire the unified `/pdf-convert` skill interface, docs, validators, and live multi-book verification in Phase 5.
