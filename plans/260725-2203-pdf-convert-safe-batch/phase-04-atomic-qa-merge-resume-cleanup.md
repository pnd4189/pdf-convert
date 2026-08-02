---
phase: 4
title: "Atomic QA Merge Resume & Cleanup"
status: pending
priority: P1
effort: "1.5d"
dependencies: [1, 2, 3]
---

# Phase 4: Atomic QA Merge Resume & Cleanup

## Overview

Turn page QA, merge, resume, and cleanup into explicit transactional stages.
QA emits machine-readable failed-page sets; merge consumes only the complete,
validated page store and writes a schema/source-checked temporary JSON followed
by an atomic rename. A crash, OOM, timeout, or malformed model response can
never be mistaken for a successful non-empty output.

## Context Links

- Plan: [plan.md](./plan.md)
- Current QA exit-only behavior:
  `skill/pdf-vision-parser/scripts/step2.75_qa_sweep.py:148-319`
- Current whole-directory retry: `run-folder.sh:169-188`
- Current non-atomic merge:
  `skill/pdf-vision-parser/scripts/step3_merge.py:188-243`
- Current O(N²)-style grounding lookup:
  `skill/pdf-vision-parser/scripts/step3_merge.py:128-159`
- Current cleanup is disabled by explicit `--md-dir`:
  `skill/pdf-vision-parser/scripts/step3_merge.py:239-243`
- Research: [batch/test report](../reports/researcher-batch-test-260725.md)

## Key Insights

- `[ -s output.json ]` is not an artifact contract: a truncated JSON can be
  non-empty, and the current merge writes directly to the final path before
  parsing it again.
- QA currently reports aggregate exit codes, so the wrapper cannot target the
  exact failed pages and instead reruns a whole vision session. This can waste
  context and reintroduce valid/invalid page mixing.
- The merge currently retains `split_level`, `chunk_level`, `full_parts`, and
  grounding structures simultaneously. Large outputs need a two-pass/streaming
  writer and page-indexed grounding lookup.

## Requirements

### Functional

- Refactor `step2.75_qa_sweep.py` to return/write a versioned JSON report with
  expected/present/missing pages, per-page hard/soft issues, valid page hashes,
  slice ID, source/policy fingerprints, and an overall status. Keep CLI exit
  codes for compatibility, but make the JSON report authoritative.
- QA reads and releases one bounded page file at a time, retains only issue
  codes/hashes and capped diagnostic snippets, and never concatenates all page
  markdown into its process or report.
- Define strict page validity: expected filename/range, UTF-8 parse, required
  exact `VISION_SOURCE` path/render-hash binding, anchor/table contract, one
  canonical `page_<zero-based-id>.md` name, and no `.part`/uncommitted marker.
  Preserve the verified-blank exception, but bind it to the expected PNG and
  emit an explicit empty `split_level` entry so exact page count remains true.
  Hard issues block promotion. `PDF_SOFT_QA_POLICY` defaults to `reject`; an
  explicit `allow-with-warning` value is fingerprinted and recorded in the
  `<output>.provenance.json` sidecar.
- Add no-progress detection and a bounded per-page repair count. A retry may
  replace only failed page files in a fresh slice service; it may not delete or
  rewrite already-valid pages silently.
- Disable `force_accept_pages.py` in safe-batch mode; it cannot downgrade HARD
  structural failures through `QA_WARNING` and make them mergeable. Legacy use
  remains explicit/outside the safe artifact contract.
- Refactor `step3_merge.py` to:
  - consume the manifest's exact page set and source hash;
  - write to a same-directory temporary path with restrictive permissions;
  - stream page/chunk/grounding sections and `top_level.full_markdown` through
    an incremental JSON-string escaper/spool so the required public field is
    never built as one Python string;
  - build grounding indexes by page rather than scanning every element for each
    anchor;
  - validate syntax/schema with a bounded streaming validator (never
    `json.load` the full artifact), fsync the temporary file, use atomic
    `os.replace` to the final path, then fsync the parent directory;
  - emit no final artifact on validation failure.
- Before extracting any public field, validate the raw page's exact
  `VISION_SOURCE` path/render hash, then remove the entire `VISION_SOURCE`
  comment from `full_markdown`, `split_level`, and chunk content. The public
  representation is always **omitted**, never an implementation-dependent
  identifier; exact source/PNG path and render hash stay only in the 0600
  provenance sidecar and local checkpoint state.
- Preserve all existing ADE keys and allowed v1/v2 schema semantics. Put job,
  source snapshot, policy/model, output hash, and validation evidence in a
  same-basename `<output>.provenance.json` atomic sidecar. Final validation checks the sidecar,
  output hash, allowed schema version, exact page count, canonical unique page/
  chunk IDs, and streaming JSON validity; a missing/mismatched sidecar means
  rebuild, not skip.
- `step4_quality_report.py` is explicitly excluded/deprecated from the safe
  supervisor path and is never a progression signal. The only authoritative
  sidecar is `<output>.provenance.json`, written last as the commit marker;
  legacy `.quality.json` files are ignored for resume/skip decisions. A
  non-atomic quality report must never be treated as a completed output.
- Publish final JSON first and the provenance sidecar last as the commit marker.
  A crash between them leaves a sidecar/hash mismatch and forces validation/
  rebuild; it can never make an uncommitted output skippable.
- Replace hard-coded output paths in `run-folder.sh`, preparation manifest, and
  merge with one validated absolute `PDF_OUTPUT_DIR` (default resolved once to
  `<invocation-cwd>/pdf-convert-output`, never a historical machine path).
  Final JSON stores only source basename/format; absolute paths remain local in
  0600 control state and are redacted from reports.
- Add cleanup rules: after final JSON and provenance commit validate, success
  removes PNGs, `.part` files, slice workspaces, immutable source snapshot,
  canonical page versions, and per-job checkpoint state, retaining only a
  bounded batch ledger. Failure keeps only manifest/status/QA/log/page
  checkpoints needed for resume.
  The snapshot path and deletion point are explicit: delete the full snapshot
  and completed state only after the final JSON and last sidecar commit marker
  are durable; retain only hash/size/status metadata in a bounded ledger.
  Terminal failed jobs retain a snapshot only while resumability is enabled and
  remain subject to the global quota. Cleanup is path- and job-ID-validated and
  idempotent. Enforce per-job/global checkpoint+log byte quotas, low-disk stop,
  and an operator prune command; never retain every failed PNG/log indefinitely
  across a 100+ file run.
- The prune command acquires the same user-wide lock, skips active owner leases,
  reports retained/deleted bytes, and cannot race page promotion or cleanup.
  Its stable operator interface is `bash run-folder.sh prune
  [--state-root PATH] [--older-than SECONDS] [--max-bytes BYTES] [--dry-run]
  [--yes]`; it launches the bounded maintenance service and delegates to
  `batch_supervisor.py prune`. Omission of `--dry-run` requires `--yes` in
  unattended operation. Direct Python invocation is an internal implementation
  path, not an unbounded operator bypass.
- On startup/reboot, reconcile persistent status with the volatile runtime root:
  missing PNG/log/temp artifacts transition `running`/`complete` claims back to
  `aborted`/`pending` and re-render from the immutable snapshot; missing runtime
  files never count as completed pages.

### Non-functional

- Merge/QA run inside the same resource-bounded service policy as agy; they
  cannot become an uncapped memory escape after the model exits.
- A crash at any point leaves either the previous valid final output or a
  resumable checkpoint, never a half-claimed final file.
- Reports are bounded summaries; do not duplicate full page text in logs.

## Architecture

```text
slice md → QA report (atomic)
       ├─ HARD/missing → retry exact pages or retain checkpoint
       └─ PASS/SOFT-allowed → promote pages
all pages complete → streaming merge.part
       → schema/source/page validation → fsync + rename → cleanup
```

Each page version is immutable and content-addressed. Promotion writes the new
version, then atomically commits a status record pointing to its hash; resume
reconciles an interruption between those operations by validating/adopting or
discarding the unreferenced version. It never overwrites a version in place.
`atomic_state.py` selects only `pending`/`aborted`/`qa_failed` ranges.
The supervisor records the full disk-budget components before every stage:
source snapshot, active PNG/model output, remaining page cap, merge temporary
and final output caps, provenance/state, already-retained quota, and recovery
reserve. A low-disk or failed reservation stops before writing the next stage.

## File Inventory

| Action | Path | Test impact |
|---|---|---|
| Modify | `skill/pdf-vision-parser/scripts/step2.75_qa_sweep.py` | JSON report/page targeting tests |
| Modify | `skill/pdf-vision-parser/scripts/step3_merge.py` | Atomic/streaming/schema tests |
| Create | `skill/pdf-vision-parser/scripts/lib/page_validation.py` | Shared canonical page/blank/QA validation |
| Create | `skill/pdf-vision-parser/scripts/lib/streaming_json.py` | Incremental JSON string/write/validate helpers |
| Modify | `skill/pdf-vision-parser/scripts/lib/atomic_state.py` | Transition/cleanup tests |
| Modify | `skill/pdf-vision-parser/scripts/batch_supervisor.py` | Retry/resume/cleanup integration |
| Modify | `skill/pdf-vision-parser/scripts/prepare_native_workspace.sh` | Atomic authoritative manifest |
| Modify | `skill/pdf-vision-parser/scripts/force_accept_pages.py` | Refuse safe-batch HARD bypass |
| Create | `skill/pdf-vision-parser/scripts/tests/test_qa_reports.py` | Hard/soft/missing-page cases |
| Create | `skill/pdf-vision-parser/scripts/tests/test_atomic_merge.py` | Crash/partial/output validity cases |
| Create | `skill/pdf-vision-parser/scripts/tests/test_resume_cleanup.py` | Restart and filesystem lifecycle |

## Tests Before

1. Write QA fixtures containing missing pages, invalid anchors, malformed boxes,
   wrong-page/path/hash markers, soft visual warnings, duplicate/alias filenames,
   verified blank pages, and valid pages mixed in one slice; assert exact report.
2. Write merge tests that interrupt/fail before rename, corrupt the `.part`,
   mutate the source, and supply incomplete/duplicate pages; final output must
   remain absent or previous-valid. Include a golden privacy fixture proving
   absolute `VISION_SOURCE` paths never enter public JSON.
3. Write memory/streaming tests over many generated page files and assert merge
   does not retain every raw page or `full_markdown` string, and validation does
   not reload the final artifact wholesale.
4. Write cleanup/resume tests for success, OOM, SIGTERM, disk-low, stale policy,
   interrupted promotion/status commit, quota/prune under the global lock,
   force-accept rejection, runtime-root deletion/reboot reconciliation, source
   snapshot deletion/ledger compaction, and a second invocation after an
   interrupted first run.
5. Test `bash run-folder.sh prune --older-than ... [--dry-run] [--yes]` under
   the global lock, including active-lease exclusion and byte/count reporting;
   assert the safe supervisor never invokes legacy `step4_quality_report.py`.

## Refactor

1. Separate QA analysis from process exit; serialize the report atomically and
   preserve the existing exit-code contract.
2. Introduce page promotion and status transitions through `atomic_state.py`.
3. Rewrite merge output construction/validation as bounded passes; preserve the
   ADE JSON contract and write supervisor provenance separately.
4. Wrap QA/merge/cleanup in `resource_service.py` and make supervisor decisions
   depend on validated reports, never `find|wc -l` or `[ -s ]`.
5. Add idempotent cleanup and explicit checkpoint retention on all failure
   paths, including signals and exceptions.

## Tests After

- Run focused QA/merge/resume tests and all existing accuracy/extended-format
  tests.
- Run a real multi-slice PDF, interrupt between slices, resume, and compare page
  IDs/hash/metadata against an uninterrupted run.
- Run a large-output merge under the memory cap and inspect cgroup peak/swap,
  temp-file lifecycle, final JSON parse, and disk usage before/after.

## Test Scenario Matrix

| Scenario | Expected result |
|---|---|
| Missing page 17 | QA lists page 17 only; retry does not replay valid pages |
| HARD QA after max attempts | Stop, retain checkpoint; no final JSON |
| SOFT-only QA | Merge only when explicitly allowed; warning in provenance sidecar |
| Verified blank page | Counts as expected page with explicit empty split entry |
| Unexpected page file | QA/merge rejects it; no cross-slice contamination |
| Kill during merge | `.part` may remain; final path unchanged; resume cleans/retries |
| Corrupt final JSON | Invalidated/quarantined; rebuild from checkpoint |
| Source bytes changed | Checkpoint/output rejected; new job ID |
| 1000 page files | Streaming merge within cap; exact count and unique IDs |
| Kill between page version/status commit | Resume reconciles without duplicate/loss |
| Checkpoint/log quota reached | Stop/prune per policy; never fill disk silently |
| Concurrent prune | Global lock serializes it; active owner roots are skipped |
| Runtime root lost after reboot | Volatile claims become pending/aborted and re-render from snapshot |
| Successful completion | Atomic final + transient slice cleanup |
| Failure/low disk | Checkpoint/log retained; no broad recursive deletion |

## Function / Interface Checklist

- [ ] `run_qa()` returns a structured report and exact failed-page sets.
- [ ] `write_qa_report_atomic()` cannot expose a partial report.
- [ ] `is_valid_page_file()` is shared by QA, promotion, and resume.
- [ ] `write_json_string_stream()` never materializes full document markdown.
- [ ] `validate_json_stream()` checks structure/counts/hash under the merge cap.
- [ ] `merge_to_temp()` never opens the final path for writing.
- [ ] `validate_final_artifact()` checks source/policy/page/schema invariants.
- [ ] Public JSON contains no absolute local source/PNG/control paths; sidecar
  retains hashes and paths with restrictive permissions.
- [ ] `cleanup_job()` is idempotent, root-confined, and status-aware.
- [ ] `prune` has a named CLI interface, lock acquisition, active-lease skip,
  and bounded retention report.
- [ ] Grounding enrichment uses a page index, not repeated full-cache scans.

## Dependency Map

Depends on all earlier phases. Phase 5 consumes the final artifact contract,
resource metrics, and cleanup/checkpoint behavior for end-to-end acceptance.

## Implementation Steps

1. Add QA-report, atomic-merge, and resume/cleanup tests first.
2. Implement structured QA and exact page promotion.
3. Implement streaming/atomic merge and final artifact validation.
4. Integrate retry/no-progress/cleanup decisions into the supervisor.
5. Run interruption and large-output tests under the real cgroup service.

## Success Criteria

- [ ] No partial/non-empty JSON is ever accepted as success.
- [ ] QA identifies exact pages and retries only those pages/slices.
- [ ] Merge peak memory and temporary disk usage remain bounded and measured.
- [ ] Resume after interruption produces the same validated page coverage and
  metadata as an uninterrupted run.
- [ ] Success cleanup and failure retention are both observable and idempotent.

## Risk Assessment

| Risk | Impact | Mitigation |
|---|---|---|
| Streaming writer changes JSON punctuation/order | Consumer breakage | Golden schema tests + parse/metadata validation |
| QA soft policy hides quality debt | Bad semantic output | Default hard-stop; explicit opt-in and warning metadata |
| Cleanup deletes useful diagnostics | Difficult recovery | Retain bounded checkpoint/report/log; root/job validation |
| Resume mixes old/new profiles | Inconsistent pages | Policy/source fingerprint gates every promotion |

## Security Considerations

- Use a same-directory temp file with restrictive mode; never expose partial
  output at the public final path.
- Validate IDs/paths before deleting or replacing files; reject symlinked paths
  that escape the job root.
- Do not include raw document text in error logs or reports beyond bounded
  snippets needed for diagnosis.

## Next Steps

Phase 5 will exercise the complete lifecycle on representative and 100+ file
batches, then update operator-facing skill/workflow documentation.
