# PDF-Convert Sequential Batch Architecture Review

**Date:** 2026-07-25  
**Scope:** `run-folder.sh`, `prepare_native_workspace.sh`, `step1_docling_parse.py`, `step1.5_render_pages.py`, `step2.75_qa_sweep.py`, `step3_merge.py`, `tests/test_stress_large_pdf.py`

## Verified Flow

- Folder-level execution is sequential: `run-folder.sh:118-123,206-257`.
- Workspace is deterministic per PDF: `/tmp/pdf_convert_${OUTPUT_NAME}` in `prepare_native_workspace.sh:58-65`.
- Docling requests page batches but still accumulates them through
  `all_pages.extend(...)` in `step1_docling_parse.py`; it is not a bounded PDF
  runtime path and must remain outside supervised PDF conversion.
- Page image rendering is one page at a time: `step1.5_render_pages.py:21-37`.
- QA is manifest-driven and can skip visual audit for PDF vision-only mode: `step2.75_qa_sweep.py:152-160,185-193,253-319`.
- Merge currently writes final JSON directly, then validates it: `step3_merge.py:226-243`.

## Options

### 1. Keep Current Shape, Add Hardening

Use the existing sequential folder wrapper + per-file `agy` session, but make cgroup caps mandatory, keep the deterministic workspace, and add atomic final JSON write.

- Pros: smallest change, lowest risk, preserves current batch behavior.
- Cons: still depends on one long model session per file; weakest against context accumulation on very large or image-heavy PDFs.

### 2. Recommended: File Supervisor + Fixed Page Slices

Keep `run-folder.sh` as outer orchestrator, but split each PDF into fixed page slices (size by content class, not only count) and give each slice a fresh `agy` session and fresh cgroup scope. Persist per-slice completion in the manifest before merge.

- Pros: bounds context/process lifetime, true resume from last completed slice, safer for 200MB+ PDFs.
- Cons: more orchestration code, more session launches, slightly slower.

### 3. Maximum Isolation: One Page, One Worker

Each page is processed in its own cold session and written independently; merge only after all page files are durable.

- Pros: best isolation, easiest failure recovery, strongest against runaway context or memory growth.
- Cons: highest overhead, more slow on long docs, more shell/process churn.

## Recommendation

Pick option 2.

Reason: it matches the current manifest-based design (`prepare_native_workspace.sh:148-189`) while fixing the main failure mode: a single long session holding too much state. It also makes resume atomic at slice boundaries, not just at file boundaries.

## Risks

| Risk | Evidence | Mitigation |
|---|---|---|
| Non-atomic final JSON | `step3_merge.py:226-243` writes directly to final path | write temp + rename |
| Uncapped fallback when `systemd-run` is missing | `run-folder.sh:91-100` | fail hard in batch mode, or require explicit override |
| Render failure can degrade silently | `prepare_native_workspace.sh:114-118` | hard fail for PDF unless text-only mode is explicit |
| QA can accept SOFT issues that still matter semantically | `step2.75_qa_sweep.py:263-319` | keep SOFT as reviewable warning, not auto-pass for sensitive docs |

## Verification Criteria

- No folder-level parallelism.
- One PDF resume does not reprocess completed slices.
- Peak RSS stays below 12 GB under `tests/test_stress_large_pdf.py:29-30,130-183`.
- Final JSON is valid after a forced interruption and restart.
- No page count gaps between manifest pages and emitted `page_*.md`.

## Open Questions

1. What is the default slice size for mixed/image-heavy PDFs?
2. Should uncapped `systemd-run` fallback be disabled for unattended batch runs?
3. Should PDF render failure be fatal unless an explicit text-only flag is set?
