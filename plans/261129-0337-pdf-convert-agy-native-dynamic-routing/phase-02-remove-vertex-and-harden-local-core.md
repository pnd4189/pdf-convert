---
phase: 2
title: "Phase 2: Remove Vertex and Harden Local Core"
status: completed
priority: P1
effort: "1.5h"
dependencies: [1]
---

# Phase 2: Remove Vertex and Harden Local Core

## Context Links
- Plan overview: [plan.md](./plan.md)
- Phase 1 report: `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/261129-agy-model-effort-benchmark.md`
- Files audited prior to planning:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/vertex_gate_vision.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/safe_pdf_pipeline.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/batch_supervisor.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/run-folder.sh`

## Overview
Permanently remove all Vertex AI (`vertex-gate`) and headless `agy.real -p` execution paths from `/pdf-convert` so nothing in the skill can ever touch external APIs or violate `~/.local/bin/agy`'s interactive-only safety policy, while keeping every deterministic local Python module (`step1.5_render_pages.py`, `cv_grounding.py`, `ade_grounding.py`, `step2.75_qa_sweep.py`, `step3_merge.py`, `part_stitcher.py`, `prepare_slice_job.py`) intact and green under `pytest`.

## Key Insights
- Current uncommitted v3.2.0 working-tree changes contain both **high-value reusable work** (`lib/part_stitcher.py`, `lib/batch_manifest.py` `.ade_v2.json` exclusion) and **Vertex-bound code to remove** (`vertex_gate_vision.py`, Vertex wiring in `safe_pdf_pipeline.py`, `batch_supervisor.py`, `batch_runner.py`, `run-folder.sh`).
- Existing tests (`test_batch_supervisor.py`, `test_bounded_pdf_pipeline.py`, `test_resource_policy.py`, `test_resource_service.py`) validate core cgroup/filesystem/provenance invariants; cleaning Vertex out cleanly without breaking unrelated local-safety tests keeps regression protection strong.

## Requirements
- [x] Delete `vertex_gate_vision.py` completely; remove all `PDF_VERTEX_*`, `vertex-gate`, `127.0.0.1:8795`, and `aiplatform.googleapis.com` code references from active scripts.
- [x] Keep `lib/part_stitcher.py`, `lib/batch_manifest.py` (with `.ade_v2.json` exclusion), `lib/cv_grounding.py`, `lib/ade_grounding.py`, `step1.5_render_pages.py`, `step2.75_qa_sweep.py`, `step3_merge.py`, and `prepare_slice_job.py` intact and verified.
- [x] Make legacy headless entrypoints (`safe_pdf_pipeline.py` vision stage, `run-folder.sh` conversion subcommands) fail closed with a clear message directing the user to run `/pdf-convert` inside interactive `agy`, while keeping local deterministic utilities (`status`, `prune`, `dry-run` inspection) functional.
- [x] Update affected unit tests cleanly (no weakened assertions; remove only obsolete Vertex-gate tests and keep all CV/ADE/stitcher/policy/supervisor tests passing).

## Related Code Files
- Delete:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/vertex_gate_vision.py`
- Modify:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/safe_pdf_pipeline.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/batch_supervisor.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/run-folder.sh`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/test_cv_grounding_and_ade.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/test_batch_supervisor.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/test_batch_runner_and_stitcher.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/test_bounded_pdf_pipeline.py` (verify & update if any test mocks `vertex_gate_vision`)

## Implementation Steps
1. **Audit exact test dependencies on `vertex_gate_vision`:** Run `grep -rn "vertex_gate\|PDF_VERTEX\|EXIT_GATE" skill/pdf-convert/scripts/` to list every remaining import or test reference.
2. **Delete `vertex_gate_vision.py`:** Remove `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/vertex_gate_vision.py`.
3. **Strip Vertex from `safe_pdf_pipeline.py` and `batch_supervisor.py`:**
   - Remove `from vertex_gate_vision import ...`, `GateHardStopFailure`/`GateDailyCapFailure`/`GateBusyFailure`, `_validate_vertex_gate_url()`, and `PDF_VERTEX_*` env allowlist entries.
   - In `safe_pdf_pipeline.py`, make the vision stage raise `PipelineError("headless vision extraction is disabled; invoke /pdf-convert inside interactive agy")` so no headless subprocess can ever call an external API or `agy -p`.
   - In `batch_supervisor.py`, default `_configured_models()` to `["agy-native"]` (overridable via `PDF_MODEL`) and drop exit codes `74`/`75`/`76`.
4. **Update `run-folder.sh`:** Remove `vertex-gate` help text and headless batch conversion references; route `status` and `prune` cleanly and print an explicit message pointing users to `/pdf-convert --folder ...` inside `agy` if they invoke headless conversion directly.
5. **Clean obsolete Vertex tests & keep stitcher/CV/ADE tests green:**
   - Remove `test_h5_vertex_gate_vision_*` from `test_cv_grounding_and_ade.py`.
   - Update `test_batch_supervisor.py` model_set fixture to match `_configured_models()`.
   - Remove Vertex-only test functions from `test_batch_runner_and_stitcher.py` while keeping `test_batch_manifest_excludes_ade_v2_sidecar` and `test_part_stitcher_lossless_split_reuse_and_streaming_stitch` intact. (The Vertex-bound `batch_runner.py` itself will be replaced cleanly by `agy_batch_cli.py` in Phase 4.)
6. **Verify zero-Vertex invariant and green pytest:** Run the verification commands below.

## Todo
- [x] Delete `skill/pdf-convert/scripts/vertex_gate_vision.py`
- [x] Strip all Vertex imports/env vars from `safe_pdf_pipeline.py` and `batch_supervisor.py`
- [x] Update `run-folder.sh` to remove Vertex references and fail closed on headless vision
- [x] Clean obsolete Vertex tests while keeping all local core & `part_stitcher` tests passing
- [x] Verify zero executable `vertex-gate` / `aiplatform` / `agy.real` hits and `0` pytest failures

## Success Criteria
- Zero matches from:
  ```bash
  grep -rn "vertex_gate\|vertex-gate\|PDF_VERTEX\|aiplatform\.googleapis\.com\|agy\.real" \
    "/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/" \
    "/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/run-folder.sh" \
    --exclude-dir=tests --exclude-dir=__pycache__ --exclude="batch_runner.py"
  ```
  *(Note: `batch_runner.py` is deleted in Phase 4 once `agy_batch_cli.py` replaces it.)*
- `bash -n "/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/run-folder.sh"` exits `0`.
- `$HOME/.claude/skills/.venv/bin/python3 -m pytest "/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/tests/" -q` exits `0` with `0` failures.

## Risk Assessment
- **Risk:** Deleting `vertex_gate_vision.py` before Phase 4 could break imports in `batch_runner.py` during intermediate pytest runs.
  - **Mitigation:** Either delete `batch_runner.py` in Phase 2 (migrating reusable pure helpers like `_is_fuse_or_network_path` directly into `lib/part_stitcher.py` or a scratch list for Phase 4) OR remove `test_batch_runner_*` imports in Phase 2 and replace them with `test_agy_batch_cli.py` in Phase 4. Prefer deleting `batch_runner.py` cleanly in Phase 2 or stubbing zero Vertex imports so `pytest` stays 100% green at every commit boundary.

## Security Considerations
- Enforces the owner's hard constraint: 0 external API calls, 0 credential reads, 0 headless `agy -p` calls.

## Next Steps
- Proceed immediately to Phase 3 (`lib/model_selector.py` and `lib/page_router.py`).
