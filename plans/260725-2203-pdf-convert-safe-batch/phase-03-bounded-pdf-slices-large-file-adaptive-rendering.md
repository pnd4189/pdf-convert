---
phase: 3
title: "Bounded PDF Slices & Large-File Adaptive Rendering"
status: pending
priority: P1
effort: "2d"
dependencies: [1, 2]
---

# Phase 3: Bounded PDF Slices & Large-File Adaptive Rendering

## Overview

Make PDF processing genuinely slice-bounded. The supervisor prepares only
metadata, renders one fixed page range, starts one fresh agy session for that
range, and promotes only validated page files. Supervised PDF runtime never
enters Docling; the existing low-level PDF parser remains callable only by
offline accuracy tooling. Files over 200 MB (or with an extreme pixel profile) use the approved
200→150 DPI adaptive policy and one-page emergency fallback; unsafe pages stop
with a precise diagnostic.

## Context Links

- Plan: [plan.md](./plan.md)
- Current full render loop: `skill/pdf-vision-parser/scripts/step1.5_render_pages.py:21-37`
- Current PDF/Docling branch: `skill/pdf-vision-parser/scripts/prepare_native_workspace.sh:77-129`
- Current fast path renders all PDF pages and may install a dependency at
  runtime: `skill/pdf-vision-parser/scripts/step1_split.py:16-20`, `66-75`
- Current prompt asks for all pages in one session:
  `skill/pdf-vision-parser/scripts/ade_prompt_vision.txt:1`, `30-32`
- Research: [batch/test report](../reports/researcher-batch-test-260725.md)

## Key Insights

- PyMuPDF already renders one pixmap at a time, but the current wrapper still
  materializes every page to disk before one long agy conversation. Disk and
  context lifetime, not only Python RSS, must be bounded per slice.
- The skill documentation says PDF is vision-only while the current prepare
  script sends text-rich PDFs through Docling. This contradiction must be
  removed: supervised PDF runtime is vision-only; Docling remains for non-PDF
  runtime formats and the explicit offline PDF accuracy test only.
- Fixed slices are a process boundary. A new agy process per slice is the
  enforceable context reset; wording such as “process in chunks” is not enough.

## Requirements

### Functional

- Extend `step1.5_render_pages.py` with an explicit source path, inclusive page
  range, DPI, pixel budget, and output directory. Render only that range, one
  page at a time, using `.part` files followed by atomic rename; delete stale
  partials before retry.
- Add a metadata-only PDF inspection path to
  `prepare_native_workspace.sh` (or a small helper) that records page count,
  page dimensions, source hash, and render profile without rendering all pages
  or invoking Docling. The runtime router never calls Docling for PDF, but keep
  low-level `step1_docling_parse.py` PDF support for offline accuracy tooling
  and `test_accuracy_gate.py`; test this compatibility explicitly.
- Remove the reachable all-page PDF fast path: make `step1_split.py` delegate
  PDF ranges to the bounded renderer (or reject unsupervised PDF input), retain
  image normalization, and replace its runtime `pip install` with a fail-closed
  dependency preflight.
- Change `ade_prompt_vision.txt` to accept `slice_id`, start/end page, exact PNG
  names, and exact destination directory. It must never ask a model to process
  an entire document or infer missing pages. A fresh process handles every
  slice; only valid existing page files may be skipped.
- Put explicit mapping in every slice: source page/PNG `N` is 1-based, while
  canonical Markdown/ADE page ID is `N-1`. `VISION_SOURCE` must match the exact
  expected PNG basename and render hash; duplicate aliases such as
  `page_1.md` plus `page_0001.md` are rejected.
- Stage each slice under a job-specific directory containing only its PNGs and
  markdown. After QA, atomically promote page files to the canonical page store
  and remove slice PNGs/temp data. On failure, retain the slice manifest, QA
  report, and failed page files only.
- Retry only missing/invalid pages or the current slice, with a no-progress
  guard; never rerun all pages after one QA failure. Progress means a larger
  valid-page hash set or a smaller hard-issue signature. Two consecutive
  unchanged attempts stop the slice (within the absolute 3-attempt cap).
- Route every safe PDF request through `pdf_convert_dispatch.py`/supervisor
  `--file`; inline active-model vision is removed. The installer exposes the
  slash workflow only after a verified agy pre-dispatch hook; otherwise
  `/pdf-convert` is disabled and operators use the exact external command.
- The safe supervisor rejects DOCX/PPTX/EPUB/HTML/image inputs with an explicit
  `NON_PDF_UNSUPPORTED_IN_SAFE_BATCH` result. Non-PDF `/pdf-convert` support is
  deprecated for the safe release; existing non-PDF scripts remain callable
  only through explicitly legacy/direct invocations outside this plan and are
  not advertised as resource-contained by this plan.

### Non-functional

- Normal profile remains fixed-slice and bounded even for small PDFs; no single
  PDF-wide agy context is permitted.
- The slice budget covers image pixels, prompt size, expected page-output bytes,
  and file count. If a single page still exceeds the model/runtime budget after
  one-page fallback, stop with a checkpoint rather than launch an unbounded
  context attempt.
- Enforce the Phase 1 context ceilings before launch: prompt UTF-8 ≤64 KiB,
  total encoded PNG bytes ≤32 MiB, slice output ≤32 MiB, and estimated visual
  context ≤64,000 tokens when agy reports token usage. Record request-byte and
  token metrics (or an explicit token-metric-unavailable reason) per slice.
- Large profile classification is `size > 200,000,000 bytes` or an equivalent
  page/pixel risk. Start at 200 DPI. If estimated decoded pixels exceed the
  configured slice budget, reduce to 150 DPI, then reduce slice to one page.
  If one page still exceeds the safe budget or disk headroom, fail closed.
- Record actual DPI, slice size, estimated pixels, reason for degradation,
  available memory, and quality warning in the supervisor manifest/provenance
  sidecar without changing the public ADE JSON contract.
- Avoid loading a whole PDF/page-image set into Python memory; close the PDF
  handle and pixmap immediately after each page.

## Architecture

```text
PDF metadata → render profile + ranges
      └─ slice-0001/{png,md,status}
           └─ bounded render service → empty cgroup
                └─ fresh agy service (exact slice prompt) → empty cgroup
                     └─ page QA service → page QA JSON
                     ├─ pass: promote page_N.md atomically, delete PNGs
                     └─ fail: retry failed pages/slice only; retain checkpoint
```

### Initial render profiles (freeze through Phase 1 boundary tests)

| Input risk | Initial slice | Initial DPI | Adaptation |
|---|---:|---:|---|
| ≤50,000,000 bytes and moderate pages/pixels | 4 pages | 300 | shrink for context/pixel/memory budget |
| 50,000,001–200,000,000 bytes or >200 pages | 2 pages | 250 | shrink slice before degrading quality |
| >200,000,000 bytes or extreme dimensions | 1 page | 200 | 150 DPI, then fail |

The planner must calculate pixels from each page's physical rectangle and DPI,
not infer safety from file byte size alone. A compressed 20 MB scan can be more
dangerous than a 250 MB text PDF. The pixel budget and dynamic memory limits
from Phase 1/2 are authoritative. These are deterministic default slice sizes;
the planner may only shrink them for safety, never grow them opportunistically.

## File Inventory

| Action | Path | Test impact |
|---|---|---|
| Modify | `skill/pdf-vision-parser/scripts/prepare_native_workspace.sh` | PDF metadata-only and routing tests |
| Modify | `skill/pdf-vision-parser/scripts/step1.5_render_pages.py` | Range/DPI/pixel/disk tests |
| Modify | `skill/pdf-vision-parser/scripts/step1_split.py` | Remove all-page/auto-install PDF bypass |
| Modify | `skill/pdf-vision-parser/scripts/requirements.txt` | Declare/pin the tested PyMuPDF dependency; no runtime install |
| Modify | `skill/pdf-vision-parser/scripts/ade_prompt_vision.txt` | Prompt contract snapshots |
| Modify | `skill/pdf-vision-parser/scripts/batch_supervisor.py` | Slice lifecycle integration |
| Create | `skill/pdf-vision-parser/scripts/tests/test_pdf_slice_render.py` | Exact range, atomic page, adaptive profile tests |
| Modify | `skill/pdf-vision-parser/scripts/tests/test_stress_large_pdf.py` | Real subprocess/resource assertions |
| Modify | `skill/pdf-vision-parser/scripts/tests/test_extended_formats.py` | Preserve non-PDF Docling/EPUB behavior |
| Modify | `skill/pdf-vision-parser/scripts/tests/test_accuracy_gate.py` | Preserve explicit offline PDF parser contract |

## Tests Before

1. Add render tests for ranges `1..1`, middle ranges, last partial range, empty
   range, invalid range, and a rerun with stale `.part`/PNG files.
2. Add profile tests at 199,999,999/200,000,000/200,000,001 bytes, oversized page
   dimensions, pixel-budget boundary, 200→150 DPI transition, one-page fallback,
   and fail-closed outcome.
3. Add tests that PDF preparation never imports/calls Docling and that the
   manifest contains `pdf_vision_only=true` and `skip_visual_audit=true`.
4. Add prompt contract tests that reject `ALL __NPAGES__ pages` wording and
   require exact slice boundaries and destination paths; test 64 KiB prompt,
   32 MiB encoded-image, and 32 MiB output boundaries on both sides.
5. Add tests for the `step1_split.py` PDF fast-path guard/delegation, absence of
   runtime package install, exact `source_page=N ↔ page_id=N-1` mapping,
   canonical filename uniqueness, and exact `VISION_SOURCE` path/hash binding.

## Refactor

1. Add range/DPI/pixel-budget arguments while retaining a compatibility mode for
   non-PDF formats; make incompatible combinations explicit errors.
2. Replace the PDF branch in `prepare_native_workspace.sh` with metadata-only
   inspection and a versioned manifest; remove the text-density Docling switch.
3. Update the supervisor to create one slice directory, invoke a bounded render
   service followed by a fresh agy service and a separate QA service, and
   promote/delete before the next slice.
4. Preserve the low-level Docling PDF parser for offline accuracy tests while
   removing it from every supervised runtime route.
5. Ensure retries use the same source/policy/model fingerprint and never reuse PNGs
   rendered at a different DPI without an explicit profile match.
6. Declare the tested PyMuPDF version in `scripts/requirements.txt` and make
   the preflight reject a different/missing interpreter module rather than
   installing or falling back at runtime.

## Tests After

- Run focused tests plus existing extended-format tests.
- Run the existing accuracy gate to prove the offline parser contract remains.
- Run a real long/scanned PDF canary with at least 200 pages or the largest
  available corpus; inspect that only one slice's PNGs exist at any moment.
- Run two separate large-file gates: (1) a real
  `>200,000,000`-byte PDF with ordinary page dimensions that selects 200 DPI,
  and (2) an extreme-dimension PDF that deterministically selects 150 DPI at
  the lower pixel budget, plus a one-page fixture that still exceeds it and
  fails closed before allocation. A padded copy may supplement byte-boundary
  coverage but cannot replace either gate. Capture chosen DPI, pixel estimates,
  cgroup peak, disk headroom, context bytes/tokens, and cleanup.
- Verify a forced slice OOM/timeout leaves a resumable checkpoint and does not
  cause a whole-file replay.
- Run the first real one/two-slice agy canary inside the Phase 2 sandbox and
  assert repo/source/output/control sentinels remain unchanged.

## Test Scenario Matrix

| Scenario | Expected result |
|---|---|
| 1000-page text PDF | Finite slices; one agy process per slice; no full-page prompt |
| 201-page scanned PDF | Large/page profile; bounded PNG directory |
| >200 MB normal pages | 200 DPI, logged profile, no Docling |
| Huge page at 200 DPI | Separate 150-DPI branch is measured; one-page overflow fails before allocation |
| Render interrupted | `.part` removed; slice remains pending/aborted |
| Existing valid page | Skip only that page; invalid/missing page reprocessed |
| Unexpected/out-of-range page output | Reject; never promote into canonical store |
| One page exceeds context/output budget | Stop safely with checkpoint and diagnostic |
| Inline PDF requires multiple slices | Refuse/reroute before rendering; no long interactive session |
| Direct PDF slash call | Verified hook dispatches, or slash is unexposed and external command is required |
| PDF `--fast` request | Same bounded range policy; never all-page 300 DPI |
| PDF with no text layer | Still vision-only; no Docling dependency |
| DOCX/EPUB/HTML/image in safe supervisor | Explicit non-PDF rejection; no legacy uncapped fallback |
| DOCX/EPUB outside safe supervisor | Existing compatibility tests remain separate and out of this safety claim |

## Function / Interface Checklist

- [ ] `inspect_pdf()` reads metadata without rendering all pages.
- [ ] `choose_render_profile()` returns DPI/slice/pixel estimate/reason.
- [ ] `render_page_range()` emits only the requested pages with atomic files.
- [ ] `build_slice_prompt()` names exact source/destination pages.
- [ ] `promote_slice_pages()` verifies range/hash before moving files.
- [ ] `is_valid_page_file()` enforces marker + page identity and either valid
  content or the explicit verified-blank record.

## Dependency Map

Depends on Phase 1 policy/state and Phase 2 service execution. Phase 4 consumes
the canonical page store and per-slice QA/status files. Phase 5 exercises real
large PDFs and documents the operator-facing profile choices.

## Implementation Steps

1. Write range/profile/prompt tests before changing the render and prepare
   scripts.
2. Implement metadata-only PDF inspection and adaptive profile calculation.
3. Implement bounded range rendering with atomic page files and disk checks.
4. Update the prompt and supervisor slice lifecycle; make PDF bypass Docling.
5. Run synthetic and real canaries; record resource evidence for Phase 4.

## Success Criteria

- [ ] No supervised PDF runtime calls Docling or renders outside the active
  slice; the explicit offline accuracy-tool parser remains callable.
- [ ] Each slice has a fresh agy process and a bounded prompt/file set.
- [ ] No slice launches until its prompt/image/output byte budget is proven;
  unavailable token telemetry is reported rather than implied.
- [ ] >200 MB policy demonstrably selects 200/150 DPI or fails safely, with no
  silent quality downgrade.
- [ ] Interrupted/failed slices resume from exact page checkpoints and delete
  successful transient images.

## Risk Assessment

| Risk | Impact | Mitigation |
|---|---|---|
| DPI reduction harms OCR quality | Lower semantic accuracy | Log warning, retain profile metadata, QA every page, allow explicit user override only within cap |
| Page dimensions are malformed/encrypted | Renderer crash or unsafe allocation | Validate dimensions, catch errors, fail one slice with checkpoint |
| Disk fills from PNGs | Host impact | Per-slice disk budget/preflight and immediate cleanup |
| Prompt page numbering drifts | Misgrounded output | Exact range manifest + page identity QA + zero/one-based tests |

## Security Considerations

- Treat source paths and filenames as data; pass them as argv and keep slice
  directories inside a validated job root.
- Agy gets read-only PNGs and a dedicated writable model-output/log directory;
  source, repository, control state, canonical page store, and final output are
  outside its OS sandbox.
- Never delete a workspace unless its manifest belongs to the current job ID and
  its final status is validated success.

## Next Steps

After bounded slices and PDF-only routing are proven, Phase 4 can make QA/merge
and final output atomic without reintroducing large in-memory aggregations.
