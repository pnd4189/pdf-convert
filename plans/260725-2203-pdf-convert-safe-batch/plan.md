---
title: "PDF-Convert Safe Sequential Batch Architecture"
description: "Bound memory, context, and process lifetime for sequential agy PDF batch conversion with fixed slices and fail-closed recovery."
status: in_progress
priority: P1
branch: "master"
tags: [bugfix, refactor, infra, critical, tech-debt]
blockedBy: []
blocks: []
created: "2026-07-25T15:03:20.822Z"
createdBy: "ck:plan"
source: skill
effort: "7d"
---

# PDF-Convert Safe Sequential Batch Architecture

## Overview

Harden the `/pdf-convert` batch path on agy CLI so every PDF is processed in a
strictly sequential, resource-bounded lifecycle: one file, one bounded page
slice, one fresh agy process, durable checkpoint, then cleanup before the next
unit starts. The approved design is fixed slices with one-page emergency mode,
PDF vision-only routing, fail-closed cgroup enforcement, adaptive 200→150 DPI
for PDFs over 200 MB, atomic output, and resumable failure checkpoints.

This plan covers implementation only after separate approval. It preserves the
existing ADE JSON contract and does not promise zero semantic OCR errors; it
does promise bounded local memory when the required cgroup prerequisite exists,
no uncapped fallback, deterministic resume, and no hand-off to the next file
until the current process tree and artifacts are verified.

## Scope and Non-Goals

- In scope: `run-folder.sh`, the pdf-vision-parser scripts, agy process
  containment, PDF slice/render/QA/merge lifecycle, tests, and operator docs.
  The safe supervisor accepts PDF only; DOCX/PPTX/EPUB/HTML/image behavior is
  explicitly outside this safety claim and is rejected by the safe PDF entry
  point rather than silently sent through an uncapped legacy path.
- Out of scope: replacing agy/Gemini, adding parallel workers, changing the
  published ADE JSON schema, redesigning OCR semantics, or hardening the
  separate non-PDF legacy routes. Those routes retain their existing contracts
  only when invoked outside the safe PDF supervisor.
- Canonical safe entry points after implementation are the supervisor launcher
  in file or folder mode: `bash run-folder.sh --file <pdf>` dispatches to
  `batch_supervisor.py --file`, while `bash run-folder.sh --folder <folder>`
  dispatches to `--folder`. `/pdf-convert <pdf>` is exposed only when the
  installer verifies an agy pre-dispatch hook that invokes that launcher and
  grants a one-use dispatch token; a Markdown workflow is not a security
  boundary. On the current CLI, where no such hook is documented/proven, the
  safe release does not expose the slash workflow and operators use the exact
  external command. There is no uncontained fallback.

## Phases

| Phase | Name | Status |
|-------|------|--------|
| 1 | [Contracts Resource Policy & TDD Harness](./phase-01-contracts-resource-policy-tdd-harness.md) | Implemented / focused tests pass |
| 2 | [Fail-Closed Supervisor & Per-File Isolation](./phase-02-fail-closed-supervisor-per-file-isolation.md) | Implemented / real systemd canary pass |
| 3 | [Bounded PDF Slices & Large-File Adaptive Rendering](./phase-03-bounded-pdf-slices-large-file-adaptive-rendering.md) | Implemented / large-file refusal measured |
| 4 | [Atomic QA Merge Resume & Cleanup](./phase-04-atomic-qa-merge-resume-cleanup.md) | Implemented / focused tests pass |
| 5 | [Integration Validation Documentation & Rollout](./phase-05-integration-validation-documentation-rollout.md) | In progress / release evidence partial |

## Dependencies

- Existing code facts: `run-folder.sh:118-270`,
  `skill/pdf-vision-parser/scripts/prepare_native_workspace.sh:77-189`,
  `skill/pdf-vision-parser/scripts/step1.5_render_pages.py:21-37`,
  `skill/pdf-vision-parser/scripts/step2.75_qa_sweep.py:148-319`, and
  `skill/pdf-vision-parser/scripts/step3_merge.py:181-243`.
- Research: [brainstorm architecture report](../reports/brainstorm-260725-pdf-convert-sequential-batch-architecture.md).
- Resource research: [systemd containment report](../reports/researcher-systemd-resource-260725.md).
- Historical evidence: [stress report](../reports/perf-stress-260509-results.md)
  records that prior RSS tests did not execute a full Docling/agy batch.
- No unfinished PDF plan blocks this work. Older PDF plans are complete or
  superseded; the unrelated BGM plan is not a dependency.

## Approved Operating Defaults

- Fixed page slices; one-page mode when a slice cannot satisfy the pixel/memory
  budget.
- Supervised PDF runtime is always vision-only. Docling remains available for
  non-PDF runtime formats, while the existing low-level PDF parser is retained
  only for offline accuracy tooling and never called by the supervisor.
- Resource policy targets a 16 GB host, but computes caps from physical and
  currently available memory and reserves headroom dynamically.
- PDF >200 MB (or an equivalent extreme page/pixel profile) starts at 200 DPI,
  drops to 150 DPI only when the pixel budget requires it, and fails closed if
  even one page cannot be rendered safely.
- Success deletes transient PNG/slice workspace; failure retains a minimal,
  verifiable checkpoint and log.
- Missing/invalid cgroup support is a hard stop, never an uncapped fallback;
  missing or unwritable `XDG_RUNTIME_DIR` is also a hard stop with no `/tmp`
  fallback.
- “200 MB” means exactly `200,000,000` bytes in policy, docs, fingerprints, and
  boundary tests; it does not mean 200 MiB.
- `PDF_OUTPUT_DIR` is an optional absolute path; when unset the launcher resolves
  it once to `<invocation-cwd>/pdf-convert-output` (never the historical
  hard-coded `/home/dung/...` path), validates ownership/mode, and records the
  resolved path in local state only. `PDF_STATE_ROOT` resolves to
  `$XDG_STATE_HOME/pdf-convert` or `Path.home()/.local/state/pdf-convert`;
  explicit `PDF_STATE_ROOT` override wins; `XDG_RUNTIME_DIR`
  has no fallback.

## Success Criteria

- A 100+ PDF folder is processed one file and one bounded slice at a time; no
  slice keeps prior agy conversation/context alive.
- A user-wide kernel lock prevents two file/folder supervisors from running at
  once, including overlapping paths, hardlinks, and different input folders.
- Memory and swap invariants are measured: peak stays below the enforced cap,
  both the long-lived supervisor and each worker have hard caps, the worker
  cgroup's swap usage stays zero, and no descendant remains before the next
  file.
- Interrupt, OOM, timeout, malformed page, low disk, duplicate slug, source
  mutation, encrypted/corrupt PDF, and rerun scenarios resume or fail loudly
  without accepting partial JSON.
- Final JSON is written atomically, validates page/source metadata, and existing
  valid outputs are safely skipped; invalid/partial artifacts never count as
  success.
- Tests and real agy canaries demonstrate the policy. Unsupported environments
  fail closed; any required real gate reported as not runnable blocks release
  rather than silently degrading or being counted as a pass.

## Validation Log

- `ck plan validate --strict`: 0 errors, 0 warnings, 5 phases detected.
- Local systemd 255 probe: transient scope returned in 12 ms while its detached
  `sleep 3` descendant remained alive; a transient service using
  `--wait --collect --service-type=exec -p ExitType=cgroup` waited 2021 ms for
  the detached `sleep 2` descendant and left none. This empirical result locks
  service mode for unattended batches despite the research report's lower-
  complexity scope recommendation.
- User-approved adaptive DPI, PDF vision-only routing, dynamic 16 GB policy,
  failure checkpoint retention, and fail-closed cgroups remain sticky; research
  suggestions to defer or replace them were not adopted.
- Local `agy --help` exposes print/continue/conversation/sandbox flags but no
  verified workflow pre-dispatch hook. Therefore direct `/pdf-convert` safety is
  currently **not proven**: implementation must install/prove the hook or make
  the slash route refuse before render; the external supervisor command remains
  the only currently claimable safe route.
- 2026-07-26 implementation validation: 126 repository tests passed; 40 Python
  files parsed, shell syntax, diff integrity, and project dependency checks
  passed. A real one-page agy run through `run-folder.sh` completed with all
  five stage cgroups sampled/empty, swap zero, and a 205,168,640-byte peak. A
  real orphan `sleep` service was swept with no
  owned unit left. The 275,054,463-byte/449-page sample was profiled at 200 DPI
  and refused before agy because 449 minimum fresh sessions exceed the frozen
  256/file limit; prepare peaked at 33,480,704 bytes with swap zero.
- Final independent review fixes are verified in the focused suite: every
  watchdog exception reaps the agy process group, and a Linux child subreaper
  also rejects/reaps forked, `setsid`, and double-fork descendants; one active
  batch ledger pins the ordered content-hashed queue across owner restart and
  explicit prune clears abandoned legacy entries; corrupt non-finite/future
  timestamps and coerced counters fail closed under the reservation lock;
  current pressure can reject a previously frozen worker cap;
  malformed/wrongly nested ADE JSON and current-QA-policy outputs cannot commit
  or skip; duplicate/non-canonical anchor/chunk/map IDs are rejected; launcher
  handoff timeouts reap their client process; alternate XDG runtime roots cannot
  create a second user lock; and flat hashed owner slices leave no intermediate
  systemd hierarchy on new runs.
- Release status remains **partial / not signed off**. The implementation and
  bounded lifecycle are validated, but no operator-approved 100+ real agy/OCR
  corpus has run, and the 275 MB sample's complete OCR was intentionally not
  attempted. The 120-file transient-service run proves ordering/cleanup only.
  See [the bounded validation report](../reports/tester-260726-pdf-convert-safe-batch.md).

## Red-Team Resolution

The final red-team pass is recorded in
[plan-red-team-rereview-260725-pdf-convert-safe-batch.md](../reports/plan-red-team-rereview-260725-pdf-convert-safe-batch.md).
Its blockers and high-risk gaps are converted into explicit plan gates:
owner-scoped orphan sweep and lease recovery; persistent snapshot/ledger
compaction; hard `memory.swap.max=0` proof; numeric context and call/time
budgets; separate 200-DPI, 150-DPI, and one-page fail-closed canaries; full
disk-budget equation; lock-held prune; runtime-root reboot reconciliation;
separate stage units; and private sandbox/path defaults. A later audit may revise
these only with new evidence or a changed user decision.

## Initial Safety Defaults to Freeze in Phase 1

- Normal/medium/extreme fixed slice sizes are `4/2/1`; DPI starts at
  `300/250/200`, and extreme pages fall to 150 DPI only when required.
- Decoded limits start at 20,000,000 pixels/page and 40,000,000 pixels/slice;
  page markdown is capped at 8 MiB, a slice log at 16 MiB, and the model
  writable slice directory at 64 files.
- The 16 GB host policy reserves `max(6 GiB, 25% MemTotal)`, requires at least
  4 GiB safe vision-worker budget, and sets `MemoryHigh=80% MemoryMax`. Phase 1
  must validate and encode these values in the policy fingerprint. Any later
  quality-affecting relaxation (for example lower DPI) requires explicit user
  approval; a safety tightening must be justified and recorded in release
  evidence.
- Defaults: vision `TasksMax=128`/`RuntimeMaxSec=3h`; render, QA, and merge
  `TasksMax=64`/`RuntimeMaxSec=30m`; `MemorySwapMax=0` for every worker.
- The long-lived supervisor starts with a 1 GiB `MemoryMax`, 512 MiB
  `MemoryHigh`, `MemorySwapMax=0`, and `TasksMax=64`; Phase 1 boundary/load
  tests must prove or safely tighten this proposal before it is frozen.
- Each run also owns a transient `pdfc-<owner>.slice` containing the supervisor
  and at most one active stage worker. Its aggregate `MemoryMax` is the host-safe
  cap; worker service caps plus the 1 GiB supervisor cap and a 256 MiB guard
  band must fit inside it. Failure to create or enforce the slice is fail-closed.
- Free disk must remain above `max(5 GiB, 3 × estimated active-slice bytes)`
  after accounting for the source snapshot, worst-case remaining page/output
  caps, retained state/log quota, bounded logs, and the merge's
  temporary-plus-final double-write requirement. The full equation is
  recomputed before snapshot, render, QA, and merge, not only once per file.
- Failure retention defaults to `source snapshot size + 2 GiB` per job and
  20 GiB globally; keep at most the latest 3 failed attempt summaries per page,
  delete successful slice logs/PNGs, and stop for operator prune before quota is
  exceeded. If the source snapshot alone cannot fit the remaining global quota
  and recovery reserve, reject the job before copying it.
- Successful-job metadata-only ledger is capped at the latest 1,000 entries or
  64 MiB (whichever comes first); it never retains source bytes, page markdown,
  PNGs, or full prompts.
- Agy-session launch/time budgets are finite and fingerprinted: at most 3 fresh
  session launches per slice, 256 launches per file, 10,000 launches per batch,
  6 hours per file, and 72 hours per batch by default. These caps bound process
  and context lifetime; they do not pretend to cap provider turns inside one
  agy session unless verified agy telemetry exists. Operators may lower them;
  raising them requires an explicit command-line value and appears in release
  evidence. A launch is reserved before starting agy, includes fallback models,
  and stops safely with a checkpoint when exhausted.
- The private/real 100+ PDF corpus and agy quota/time budget must be selected
  before the costly Phase 5 canary; generated fixtures cannot substitute for
  this release evidence.
