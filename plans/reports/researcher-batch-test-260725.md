---
title: Research Report - pdf-convert safe sequential batch architecture
date: 2026-07-25
scope: read-only repo research
---

# Research Report: pdf-convert safe sequential batch architecture

## Summary

Current batch flow is already mostly aligned with the safe architecture goal: `run-folder.sh` is sequential, `prepare_native_workspace.sh` uses a deterministic `/tmp/pdf_convert_<slug>` workspace, `step1_docling_parse.py` streams large PDFs in 40-page batches, and `cache_utils.py` does atomic writes for the Docling cache. The strongest existing invariant is that a rerun can resume from the same workspace and skip completed PDFs by final JSON presence.

The main gaps are narrower but real: `step3_merge.py` still writes the final JSON directly, `step1.5_render_pages.py` and `step1_split.py` are fixed at 300 DPI with no adaptive pixel-budget policy, and the current tests are mostly unit/logic tests rather than real 100+ PDF sequential-batch integration tests. The right next step is to test the wrapper with real PDFs and real filesystem state, not mocks.

## Evidence Base

Primary sources:
- [`run-folder.sh`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/run-folder.sh) lines 3-30, 84-102, 118-203, 222-260
- [`skill/pdf-vision-parser/scripts/prepare_native_workspace.sh`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-vision-parser/scripts/prepare_native_workspace.sh) lines 62-190
- [`skill/pdf-vision-parser/scripts/step1_docling_parse.py`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-vision-parser/scripts/step1_docling_parse.py) lines 30-32, 57-66, 173-193
- [`skill/pdf-vision-parser/scripts/step1.5_render_pages.py`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-vision-parser/scripts/step1.5_render_pages.py) lines 21-37, 91-116
- [`skill/pdf-vision-parser/scripts/step2.75_qa_sweep.py`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-vision-parser/scripts/step2.75_qa_sweep.py) lines 148-319
- [`skill/pdf-vision-parser/scripts/step3_merge.py`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-vision-parser/scripts/step3_merge.py) lines 162-248
- [`skill/pdf-vision-parser/scripts/lib/cache_utils.py`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-vision-parser/scripts/lib/cache_utils.py) lines 36-63

Corroborating reports:
- [`plans/reports/brainstorm-260725-pdf-convert-sequential-batch-architecture.md`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/brainstorm-260725-pdf-convert-sequential-batch-architecture.md)
- [`plans/reports/pipeline-bug-fix-260512-0829-resume-capability.md`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/pipeline-bug-fix-260512-0829-resume-capability.md)
- [`plans/reports/reviewer-1-260512-0829-state-management.md`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/reviewer-1-260512-0829-state-management.md)
- [`plans/reports/perf-stress-260509-results.md`](/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/perf-stress-260509-results.md)

## Current Symbols And Files

### Orchestration
- `run-folder.sh`
  - Sequential folder wrapper, one PDF at a time.
  - Deterministic ASCII slug + workspace reuse.
  - `systemd-run` cgroup caps for prepare and vision trees.
  - Resume rule is simple: skip if final JSON already exists and is non-empty.
  - Retry loop re-runs vision on the same workspace, then QA, then merge.

### Workspace Prep
- `prepare_native_workspace.sh`
  - Deterministic workspace path: `/tmp/pdf_convert_<output_name>`.
  - Step 0 cache lookup, Step 1 Docling parse, Step 1.5 render, Step 1.7 EPUB route.
  - Manifest exports `png_dir`, `md_dir`, `pages`, `visual_candidates`, `skip_native_extraction`, `page_count`.

### Large-PDF Streaming
- `step1_docling_parse.py`
  - Large PDFs stream when `page_count > 200` or file size `> 50MB`.
  - Batches are fixed at 40 pages.
  - Cache write is atomic via `atomic_write_json`.

### Rendering
- `step1.5_render_pages.py`
  - One-page-at-a-time PyMuPDF render.
  - Fixed 300 DPI.
  - `.skip` marker for text-only EPUB/DOCX/HTML or render failure.
- `step1_split.py`
  - Fast-path PDF/image normalization.
  - Also fixed 300 DPI for PDF render.

### QA And Merge
- `step2.75_qa_sweep.py`
  - Enforces anchors, normalized boxes, HTML tables, cell IDs, vision provenance, and figure ontology.
  - Returns `0` pass, `1` hard fail, `2` soft-only.
- `step3_merge.py`
  - Merges page markdown into final JSON and builds grounding maps.
  - Writes final JSON directly to target path.
  - Cleanup is conditional and only happens in the default single-file path, not the wrapper path.
- `step4_quality_report.py`
  - Emits quality sidecar and human-readable review summary.

### Existing Tests
- `test_stress_large_pdf.py`
  - Synthetic 250-page PDF.
  - Checks streaming trigger, page-count detection, batch boundary coverage, cache key stability, and RSS ceiling.
  - Real PDF end-to-end path is optional, not the default.
- `test_extended_formats.py`
  - EPUB router unit tests, Docling markdown generation, cache key stability.
  - No full wrapper-level batch execution.
- `test_accuracy_gate.py`
  - Docling parse + corpus gate only.
  - Not a full native-vision wrapper test.

## Assessment

### What Is Already Good
- Sequential folder execution is explicit, not accidental.
- Workspace is deterministic, so resume is possible.
- Docling streaming caps RAM better than a full-document parse.
- Cache writes are atomic at the Docling layer.
- QA is manifest-driven and can separate hard structural failures from soft figure-description warnings.

### What Is Not Yet Safe Enough
- `step3_merge.py` still does a direct final-path write, so interruption can corrupt or truncate the final artifact.
- There is no adaptive DPI / pixel-budget policy today; all rasterization is fixed at 300 DPI.
- Current tests do not exercise a real 100+ PDF sequential folder with actual resume after interruption.
- Current tests do not verify cleanup behavior under failure with real files and no mocks.

## Proposed Test Matrix

| Scenario | Fixture | What to verify | Real filesystem / real PDF? |
|---|---|---|---|
| Sequential folder baseline | 100+ real PDFs in one temp folder | One-at-a-time processing, output skip on rerun, stable slug/workspace mapping | Yes |
| Resume after interruption | Same folder, kill after N files | Rerun skips completed JSONs and continues missing files only | Yes |
| Large PDF streaming | Real PDF over 200 pages or >50MB | Streaming batch split at 40 pages, no gaps or duplicates in page coverage | Yes |
| Render memory ceiling | Large PDF render step only | Peak RSS stays under the cgroup cap, process fails loudly not silently | Yes |
| QA/merge boundary | One PDF with a forced HARD QA issue | Failed page stays in workspace, merge does not claim false success | Yes |
| Atomic final output | Inject SIGTERM during merge | Final JSON is either valid or absent, never partial/corrupt | Yes |
| Cleanup safety | Successful vs failed run | Temp workspace is preserved on failure and only removed on the intended success path | Yes |
| Adaptive DPI policy, future | Large mixed-content PDF | If adaptive DPI is added, enforce page-local pixel-budget and a lower-bound quality threshold | Yes, but not implementable today |

## Resource Invariants

These should hold for every batch run:

1. One PDF at a time in `run-folder.sh`, no parallel document conversion.
2. One deterministic workspace per slug: `/tmp/pdf_convert_<slug>`.
3. One render page at a time in `step1.5_render_pages.py`, not whole-document materialization.
4. Large Docling parses must stay on the 40-page batch path when `>200 pages` or `>50MB`.
5. Final JSON must be atomic, ideally temp file + rename, not direct write.
6. Prep and vision should stay within the cgroup cap; fallback uncapped mode is a known risk.
7. Page numbering must remain consistent across PNG, MD, manifest, QA, and merge.

## Risks And Unknowns

- `step3_merge.py` direct write is the clearest correctness risk for batch safety.
- `run-folder.sh` falls back to uncapped execution when `systemd-run` is unavailable; that is dangerous for very large folders.
- The repo has no committed real 100+ PDF corpus fixture, so the batch test matrix needs a generated corpus or a private sample set.
- The current render path is fixed 300 DPI; no evidence yet for a content-adaptive DPI policy.
- No current test covers a live `agy` session interruption mid-page extraction.

## Recommendation

Ranked:

1. **Keep the current sequential wrapper architecture**. It is the best fit for this repo: small change, deterministic resume, lowest orchestration risk.
2. **Add atomic final JSON write in `step3_merge.py`**. This is the main correctness gap.
3. **Add real integration tests for 100+ PDFs and interruption/resume**. Use actual PDFs and real filesystem state, not mocks.
4. **Treat adaptive DPI as a future enhancement, not a prerequisite**. The current code has fixed 300 DPI everywhere; tests should lock that down first before changing it.

## Limitations

- I did not run the pipeline or the tests.
- I did not browse external docs; this report is repo-local by design.
- I did not inspect `agy` runtime behavior beyond the wrapper and skill files.

## Unresolved Questions

1. Should batch CI use a generated 100+ PDF corpus, or a private real corpus checked into a separate data bucket?
2. Should `step3_merge.py` switch to temp-file + rename before any batch rollout?
3. Is adaptive DPI truly required, or is fixed 300 DPI acceptable once memory caps and sequential resume are verified?
