---
phase: 3
title: "Phase 3: Dynamic Model Selector and Per-Page CV Router"
status: completed
priority: P1
effort: "2.5h"
dependencies: [1, 2]
---

# Phase 3: Dynamic Model Selector and Per-Page CV Router

## Context Links
- Plan overview: [plan.md](./plan.md)
- Phase 1 benchmark report: `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/261129-agy-model-effort-benchmark.md`
- Existing CV scaffold producer: `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/lib/cv_grounding.py` (`analyze_page_image`, lines 1050–1109)

## Overview
Implement two small, strictly pure-Python, zero-LLM-cost libraries:
1. `lib/model_selector.py` — runtime dynamic resolver that inspects the live `agy` model catalog + remaining quotas and selects `(heavy_vision, fast_vision, fallback)` by capability rules without hardcoding brittle model IDs.
2. `lib/page_router.py` — deterministic per-page complexity classifier driven by free `cv_grounding.py` scaffolds, enabling `150 DPI` digital `pdf_native` fast-path, homogeneous slice grouping (`fast` vs `heavy` slices never mixed), and automatic QA-failure escalation to `heavy_vision`.

## Key Insights
- `analyze_page_image()` in `lib/cv_grounding.py` ALREADY returns `text_source` (`pdf_native`, `pdf_hybrid`, `rapidocr`, `ink_projection_fallback`, `none`), `tables` (with `grid_type`, `has_diagonal_overlay`, `cells` including `rowspan`/`colspan`), `visual_blobs`, `blocks`, and `lines` (with per-line `conf`). Zero extra CV pass is required.
- Mixing 1 table page and 3 clean text pages in a single slice forces all 4 pages onto `heavy_vision`; homogeneous slicing saves an extra 20%–35% of heavy-tier quota.
- Hardcoded model names rot rapidly (e.g., `gemini-2.5-pro` returning 404). Capability-based dynamic selection over `agy`'s live catalog keeps `/pdf-convert` working across future Gemini generations and quota resets.

## Requirements
- [x] `lib/model_selector.py` parses the live catalog structure confirmed in Phase 1 (both full catalog entries with `quota_remaining`/`quota_resets` AND degraded `run_workflow` tier-slot mode if no live catalog was provided).
- [x] Dynamic role selection never depends on a single hardcoded model string:
  - Filters out entries with exhausted quota (`quota_remaining <= 0` unless explicitly marked credit-covered and allowed) and excludes non-vision / TTS / image-gen / embedding-only entries.
  - Selects `heavy_vision` by capability ranking: prefers mid-frontier Gemini vision family without tight weekly cap (today: Neon family at Phase 1 benchmarked effort, e.g., `medium`), gracefully falling forward to newer Gemini generations or available high-tier Gemini if Neon is renamed or depleted.
  - Selects `fast_vision` by capability ranking: prefers high-throughput lightweight Gemini vision family (today: Hydrogen family at Phase 1 benchmarked effort, e.g., `low`).
  - Supports explicit `--all-neon` / `--heavy-only` override and optional explicit `--heavy-model` / `--fast-model` override validated against the live catalog.
  - Exposes a clean `ResolvedModels` dataclass + JSON serialization for checkpointing and `provenance.json`.
- [x] `lib/page_router.py` classifies each page from its `cv_grounding.py` scaffold into `PageRoute(page_id, role, reason, recommended_dpi)`:
  - Routes to `heavy_vision` if ANY holds: `len(tables) >= 1`, `has_diagonal_overlay`, any merged cell (`rowspan > 1` or `colspan > 1`), `len(visual_blobs) >= 1`, `text_source in {"ink_projection_fallback", "none"}`, median line confidence `< 0.80` (for OCR pages), multi-column parallel layout (`>= 2` overlapping-Y column bands), `force_heavy=True` (`--all-neon`), or `escalated_from_qa=True`.
  - Routes to `fast_vision` otherwise (clean single-column text pages), setting `recommended_dpi=150` when `text_source == "pdf_native"` and `0` untexted embedded images (else `250`).
- [x] `group_homogeneous_slices(routes, fast_slice_size=4, heavy_slice_size=2)` partitions pending pages into homogeneous ordered slices (never mixing `fast_vision` and `heavy_vision` in the same slice) while preserving deterministic page order within each slice.

## Architecture
- **Stable boundary (Extension trace):**
  - `model_selector.py` owns `resolve_models(live_catalog, *, preferred_heavy_effort, preferred_fast_effort, heavy_only=False, allow_claude_fallback=False) -> ResolvedModels`.
  - Adding a new model generation (e.g., `Gemini 4.5 Krypton` or `Gemini 5`) or opting into Claude vision fallback touches ONLY the scoring table inside `model_selector.py`.
- `page_router.py` depends ONLY on plain JSON dicts from `cv_grounding.py` (zero `cv2`/`fitz` imports — fast, pure Python, independently testable).

## Related Code Files
- Create:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/lib/model_selector.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/lib/page_router.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/test_model_selector_and_page_router.py`

## Implementation Steps
1. **Create `lib/model_selector.py`:**
   - Implement catalog normalizer matching the exact live `agy` catalog schema observed in Phase 1 (handles both display-name entries like `"Gemini 4 Neon (Medium)"` and structured objects with `id`, `name`, `effort`, `quota_remaining`, `quota_resets`).
   - Implement dynamic capability scorer (`_score_heavy`, `_score_fast`) using family/generation regex + effort preference from Phase 1 benchmark + quota headroom sorting (never raising `KeyError` on unknown future model names; automatically picking highest-generation matching Gemini when current names disappear).
   - Add CLI entry point (`python3 lib/model_selector.py --catalog-json <file> [--heavy-only]`) so `agy` workflows can invoke it cleanly and get deterministic JSON output.
2. **Create `lib/page_router.py`:**
   - Implement `classify_page_scaffold(scaffold: dict, *, force_heavy: bool = False, escalated: bool = False) -> dict` returning `{"page_id", "role", "reasons", "recommended_dpi", "is_digital_fast_path"}`.
   - Implement `_detect_multicolumn(blocks)` (check if `>= 2` non-marginalia text blocks sit side-by-side with `> 40%` vertical overlap and clear horizontal separation).
   - Implement `group_homogeneous_slices(page_routes, *, fast_slice_size=4, heavy_slice_size=2) -> list[dict]` preserving book order while splitting cleanly whenever `role` switches so no slice mixes `fast_vision` and `heavy_vision`.
3. **Write thorough regression tests in `tests/test_model_selector_and_page_router.py`:**
   - Test current lineup (`Hydrogen`, `Neon`, `Carbon`, `Argon`, Claude) -> picks `Neon` (`heavy`) and `Hydrogen` (`fast`) at Phase 1 benchmarked efforts.
   - Test **future-proof extension**: replace catalog with synthetic `Gemini 5 Nova (Low/Medium/High)` + `Gemini 5 Lite (Low/Medium)` -> resolver still selects cleanly with zero crashes or hardcoded lookup failures!
   - Test **depleted quota**: `Neon` at `quota_remaining == 0` -> skips `Neon`, reports depletion clearly or selects highest remaining vision fallback.
   - Test `--heavy-only` (`--all-neon`) -> both roles resolve to `heavy_vision`.
   - Test `page_router`: clean `pdf_native` prose (`fast_vision`, `150 DPI`), ruled table (`heavy_vision`), borderless BCTC table (`heavy_vision`), diagonal overlay (`heavy_vision`), logo/stamp blob (`heavy_vision`), `ink_projection_fallback` smudged scan (`heavy_vision`), low-confidence RapidOCR (`heavy_vision`), 2-column magazine layout (`heavy_vision`), QA-escalated page (`heavy_vision`), and homogeneous slice grouping on mixed `[fast, fast, heavy, fast, fast, fast]` page streams.

## Todo
- [x] Implement `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/lib/model_selector.py`
- [x] Implement `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/lib/page_router.py`
- [x] Implement `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/test_model_selector_and_page_router.py`
- [x] Run pytest on new + existing tests and verify 0 failures

## Success Criteria
- `$HOME/.claude/skills/.venv/bin/python3 -m pytest "/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/test_model_selector_and_page_router.py" -v` passes 100%.
- Full test suite passes with `0` failures.
- Both new files stay under ~250 LOC each, pure Python with zero external API or `cv2` imports.

## Risk Assessment
- **Risk:** Overly aggressive `fast_vision` routing could send a subtle borderless table missed by CV to Hydrogen.
  - **Mitigation:** Any page with `>= 2` horizontally aligned columns or low OCR confidence routes to `heavy_vision`, AND any `fast_vision` page failing `step2.75_qa_sweep.py` automatically escalates to `heavy_vision`.

## Security Considerations
- Catalog JSON input is treated as untrusted data (bounded size read, strict schema validation, no `eval`, no shell interpolation of model strings).

## Next Steps
- Integrate `model_selector.py` and `page_router.py` into Phase 4's `agy_batch_cli.py` and `agy_pdf_workflow.py`.
