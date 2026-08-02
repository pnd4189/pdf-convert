---
phase: 1
title: "Contracts Resource Policy & TDD Harness"
status: pending
priority: P1
effort: "1d"
dependencies: []
---

# Phase 1: Contracts Resource Policy & TDD Harness

## Overview

Define the durable contracts that make bounded processing and safe resume
testable before changing the runner. Add small, pure policy/state helpers and
regression tests for source identity, slice planning, memory budgets, DPI
selection, and artifact validity. No agy call is made in this phase.

## Context Links

- Plan: [plan.md](./plan.md)
- Brainstorm evidence: [architecture report](../reports/brainstorm-260725-pdf-convert-sequential-batch-architecture.md)
- Current fail-open cap: `run-folder.sh:84-102`
- Current weak resume check: `run-folder.sh:215-218` and `run-folder.sh:259-265`
- Current schema writer: `skill/pdf-vision-parser/scripts/step3_merge.py:210-243`

## Key Insights

- A filename slug is not an identity: different names can collide and a source
  can change while retaining the same slug.
- A fixed 16G environment variable is not a proof of safety. The policy must
  reserve memory for the host, disable swap for the worker, and refuse to run
  when a safe cap cannot be enforced.
- Page mapping, source snapshot hash, model/executable/prompt identity, policy
  fingerprint, and output schema version must be persisted so a rerun cannot
  mix stale pages or model generations.

## Requirements

### Functional

- Define a versioned job manifest containing local-only canonical source path,
  SHA-256, byte size, mtime/inode evidence, page count, collision-safe job ID,
  validated output/state roots, policy fingerprint, primary/fallback model set,
  actual model per page, agy executable/version/hash, prompt hash, sandbox
  profile, and exact slice ranges.
- Freeze page identity explicitly: `source_page_start/end` and PNG numbering are
  1-based; `page_id_start/end`, `page_N.md`, anchors, QA, and ADE JSON are
  zero-based. For every page, `page_id = source_page - 1`.
- Snapshot the active source securely after an `O_NOFOLLOW` open and pre/post
  `fstat`/hash check; store the immutable per-job snapshot at
  `${XDG_STATE_HOME:-$HOME/.local/state}/pdf-convert/jobs/<job-id>/source.pdf`
  (or `Path.home()/.local/state/...` in Python) with
  0600 permissions; render that snapshot so a concurrent source edit cannot
  mix bytes across slices.
- Define slice status transitions and an atomic completion marker. A page/slice
  is complete only after its file parses, belongs to the expected range, and
  passes the required QA checks.
- Define output validity independently of file existence/non-zero size. Preserve
  the existing ADE JSON keys/schema; store source/policy/output hashes in an
  atomic supervisor-owned provenance sidecar so strict consumers are not broken.
- Define a resource policy API that returns `MemoryHigh`, `MemoryMax`,
  `MemorySwapMax=0`, task/time limits, and a fail-closed reason when unsafe.
- Define a context policy with prompt UTF-8 ≤64 KiB, encoded PNG bytes per slice
  ≤32 MiB, slice model output ≤32 MiB, and a 64,000-token visual estimate when
  the installed agy exposes one. Include all ceilings and the estimator
  version in the policy fingerprint; reject a slice before launch when the
  byte/pixel guard is exceeded.
- Define an owner lease containing boot ID, supervisor unit, nonce, heartbeat,
  and active job IDs; lease updates are atomic and startup reconciliation is
  owner-scoped. Define a metadata-only completion ledger with bounded count and
  byte limits so successful jobs do not leave full snapshots or page state
  behind.
- Define finite agy-session launch/wall-clock budgets: 3 fresh session launches
  per slice, 256 launches per file, 10,000 launches per batch, 6 hours per
  file, and 72 hours per batch as initial defaults. Reserve a launch before
  starting agy (including fallback models), persist remaining budgets, and
  fingerprint every value. Provider turns inside one session are not claimed as
  capped unless verified agy telemetry exists.

### Non-functional

- Pure helpers remain deterministic, dependency-light, and below 200 lines per
  module; no global mutable state and no model/API calls.
- Numeric defaults are the frozen values in `plan.md`; every byte unit/value is
  included in the policy fingerprint and tested at exact boundaries.
- All authoritative PDF-batch JSON (job manifest, slice/page status, QA report,
  provenance sidecar, final output) uses unique same-directory temp file,
  flush+fsync, atomic rename, and parent-directory fsync. Non-authoritative
  non-PDF analytics/cache writers are not progression signals and remain out of
  scope.
- Persist checkpoint/control state under `${XDG_STATE_HOME:-$HOME/.local/state}/pdf-convert`
  (or `Path.home()/.local/state/pdf-convert` in Python) with 0700 job roots and
  0600 artifacts. Keep regenerable PNG/temp/log data in
  `${XDG_RUNTIME_DIR}/pdf-convert`; require that variable to be set, private,
  writable, and owned by the invoking user—never silently fall back to `/tmp`.
  Do not claim the runtime root is durable across reboot.

## Architecture

Create four focused modules under `skill/pdf-vision-parser/scripts/lib/`:

1. `job_identity.py`: stable snapshot/fingerprint, bounded ASCII job/unit names,
   collision-safe output slug, provenance, and validated roots.
2. `batch_policy.py`: exact page mapping, fixed slices, large-file class,
   pixel/DPI/disk/output/log/context/session-launch/time budgets, and config
   fingerprint.
3. `resource_policy.py`: dynamic supervisor/worker limits, projected stage disk
   headroom, and effective-ancestor validation.
4. `atomic_state.py`: versioned atomic JSON, owner leases, legal status
   transitions, exact canonical page-set validation, bounded completion ledger,
   and safe-path/permission checks.

The helpers expose data only; `run-folder.sh`/the future supervisor owns process
execution. Use a stable policy fingerprint so changing DPI, slice size, prompt,
schema, model set/order, agy binary, soft-QA policy, sandbox, or resource limits
invalidates old checkpoints instead of mixing generations.

### Proposed resource policy contract

- Start the long-lived supervisor itself in a separately capped service with
  the proposed 1 GiB `MemoryMax`/512 MiB `MemoryHigh`; it is not exempt from the
  batch resource contract. Create a transient owner-scoped `pdfc-<owner>.slice`
  and place the supervisor and every stage service inside it. Set host reserve
  to `max(6 GiB, 25% MemTotal)`. Derive the aggregate slice `MemoryMax` from
  the minimum of the user cap, `MemTotal-reserve`, `MemAvailable-2 GiB`, and
  every finite ancestor's current headroom (`memory.max-memory.current`) minus
  its reserve; require aggregate headroom for the 1 GiB supervisor cap, 256 MiB
  guard band, and at least 4 GiB worker budget or return `unsafe`.
- Set each worker `MemoryMax = aggregate_slice_max - supervisor_cap -
  guard_band`; reject any negative/over-aggregate value and never infer a cap
  from the host's nominal 16 GB alone.
- Set slice and service `MemoryHigh=80% MemoryMax`, `MemorySwapMax=0`, explicit
  `TasksMax`, and stage/batch runtime limits. A user-wide kernel lock makes
  this headroom meaningful by preventing a second supervisor from consuming
  another budget.
- A successful worker requires `memory.events` OOM/OOM-kill deltas of zero,
  `memory.peak <= MemoryMax`, and an enforced cgroup `memory.swap.max == 0`
  with `memory.swap.current == 0` at start/end. If `memory.swap.peak` exists,
  record it; if it does not, do not label sampled telemetry as a peak proof—the
  hard `swap.max=0` capability is the invariant. Intentional OOM tests use a
  separate expected-failure contract.
- A stage may start only when projected free space after its worst permitted
  write remains above the frozen reserve. Define one auditable equation:
  `required = source_snapshot + active_slice + remaining_page_cap + merge_temp
  + final_output_cap + provenance/state + retained_quota + recovery_reserve`.
  Recompute it before snapshot/render/QA/merge and during each stage; terminate
  the cgroup before the reserve is crossed. Record every component in evidence.

## File Inventory

| Action | Path | Test impact |
|---|---|---|
| Create | `skill/pdf-vision-parser/scripts/lib/job_identity.py` | Snapshot, job ID, roots, provenance tests |
| Create | `skill/pdf-vision-parser/scripts/lib/batch_policy.py` | Unit tests for mapping, slices, DPI, budgets |
| Create | `skill/pdf-vision-parser/scripts/lib/resource_policy.py` | Unit tests for effective memory/task/time caps |
| Create | `skill/pdf-vision-parser/scripts/lib/atomic_state.py` | Unit tests for atomic writes, transitions, validity |
| Create | `skill/pdf-vision-parser/scripts/tests/test_batch_policy.py` | New pure-policy coverage |
| Create | `skill/pdf-vision-parser/scripts/tests/test_atomic_state.py` | New checkpoint/output coverage |
| Modify | `skill/pdf-vision-parser/scripts/lib/__init__.py` | Export only stable helpers if needed |

## Tests Before

1. Write failing tests for identical source fingerprints, source mutation,
   mutation during hashing/render, symlink input, Unicode/long slug collision
   disambiguation, secure state permissions, and policy/model fingerprint changes.
2. Write slice tests for 0/1/2/200/201/1000 pages, exact no-gap/no-overlap
   coverage, retrying only incomplete ranges, one-page emergency mode, and
   exact context prompt/PNG/output byte boundaries.
3. Write memory-policy tests for 16 GB, the separate supervisor cap, low
   `MemAvailable`, swap present, user cap below 4 GiB, a restrictive ancestor
   with non-zero `memory.current`, and unavailable cgroup capability. Add disk
   projections for snapshot, active slice, retained pages, and merge double-write.
4. Write atomic-state tests that kill/interrupt between temp write and rename,
   reject malformed JSON/partial markers, accept only exact page sets, reconcile
   missing runtime artifacts after reboot, and compact completed state after the
   final sidecar commit.

## Refactor

1. Implement the four pure modules and document the manifest/status schemas in
   their module docstrings.
2. Keep legacy callers compatible by making all new fields additive until the
   supervisor phases switch to the contracts.
3. Add explicit validation errors that include the source/job/slice identity;
   never silently coerce an unsafe value to a default.

## Tests After

- Run the focused tests with the skill venv and the repository's available test
  runner; include a property-style 1000-page arithmetic case without creating
  1000 in-memory page objects.
- Verify that the helpers do not import Docling, PyMuPDF, agy, or network SDKs.

## Test Scenario Matrix

| Scenario | Expected result |
|---|---|
| Same bytes, renamed file | Distinct human slug, same content hash; no unsafe collision |
| Same path, changed bytes | New job ID/policy generation; stale checkpoint rejected |
| Source changes while snapshotting | Snapshot rejected/retried; no mixed generation |
| 1001 pages | Finite contiguous slices; no whole-document list materialized |
| First/middle/last slice | `source_page=N` maps exactly to `page_id=N-1` |
| >200 MB + oversized page | 200 DPI → 150 DPI → one page → fail closed if still unsafe |
| Low available RAM | `unsafe`; no command may start |
| Missing cgroup capability | `unsafe`; no uncapped fallback |
| Partial output JSON | Invalid; atomic final remains absent |
| Model/fallback/prompt changes | Policy generation changes; old page set not mixed |
| Missing runtime root after reboot | Running slice becomes aborted/pending; snapshot re-renders it |
| `memory.swap.peak` unavailable | Hard `memory.swap.max=0` proof is required; no sampled-peak claim |

## Function / Interface Checklist

- [ ] `source_fingerprint(path)` includes content hash and file identity evidence.
- [ ] `create_source_snapshot(...)` performs no-follow/pre-post identity checks.
- [ ] `plan_slices(...)` returns explicit 1-based source ranges and stable IDs.
- [ ] Every slice carries explicit zero-based ADE page IDs and canonical names.
- [ ] `choose_render_profile(...)` records DPI and pixel estimates/reason.
- [ ] `estimate_context_budget(...)` rejects a slice above the encoded-request
  byte/token ceiling before any agy process starts.
- [ ] `compute_resource_limits(...)` returns limits or a fail-closed diagnostic.
- [ ] `write_json_atomic(...)` and `validate_artifact(...)` are crash-safe.
- [ ] Status transitions reject illegal regressions (e.g. complete → running).

## Dependency Map

Phase 2 consumes the job/resource contracts. Phase 3 consumes slice/profile
contracts. Phase 4 consumes status and artifact contracts. Phase 5 consumes all
published metrics and test fixtures.

## Implementation Steps

1. Add the failing tests and fixture builders described above.
2. Implement the four focused modules with typed, serializable structures and
   explicit validation errors.
3. Run focused tests, inspect generated manifests by hand, and freeze the
   contract fields before supervisor work begins.
4. Record any environment-dependent systemd assumptions as test inputs rather
   than silently baking them into pure policy code.

## Success Criteria

- [ ] All focused tests pass before phases 2–4 modify orchestration.
- [ ] A generated manifest is deterministic for the same source/config and
  invalidates cleanly after source or policy changes.
- [ ] Unsafe memory/cgroup conditions have a typed failure path and no fallback.
- [ ] No helper retains a whole PDF, all page images, or all page markdown in
  process memory.
- [ ] Missing `XDG_RUNTIME_DIR`, missing swap controller/`swap.max`, and a
  finite ancestor with insufficient current headroom all fail closed.

## Risk Assessment

| Risk | Impact | Mitigation |
|---|---|---|
| Memory formula is optimistic | Host pressure/OOM | Reserve floor + measured canary; fail closed below minimum |
| Manifest schema drifts during later phases | Resume corruption | Version + policy fingerprint; contract tests run in every phase |
| Existing callers expect old fields | Compatibility break | Additive fields and explicit adapter until migration completes |

## Security Considerations

- Resolve and validate paths under the chosen workspace/output roots; do not
  allow a manifest to direct cleanup outside those roots.
- Do not persist credentials, prompt contents, or full source data in status
  files; record hashes, paths, limits, and bounded diagnostics only.

## Next Steps

After the contract tests pass, Phase 2 can replace the current fail-open shell
scope and implement the one-file/one-slice lifecycle.
