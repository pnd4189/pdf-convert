---
phase: 5
title: "Integration Validation Documentation & Rollout"
status: in_progress
priority: P1
effort: "1d"
dependencies: [1, 2, 3, 4]
---

# Phase 5: Integration Validation Documentation & Rollout

## Overview

Validate the complete safety contract on the real agy CLI and representative
PDF/folder workloads, then publish the operator contract. This phase is the
release gate: a passing unit suite alone is insufficient. An unsupported
resource backend fails closed, and any required real large-file/100+ file gate
that is not run blocks release instead of being reported as an acceptable
unknown.

## Context Links

- Plan: [plan.md](./plan.md)
- Skill contract: `skill/pdf-vision-parser/SKILL.md`
- Workflow contract: `skill/pdf-vision-parser/pdf-convert.workflow.md`
- Existing stress limitations: [historical stress report](../reports/perf-stress-260509-results.md)
- New research: [batch/test report](../reports/researcher-batch-test-260725.md)
- Systemd research: [resource containment report](../reports/researcher-systemd-resource-260725.md)

## Key Insights

- Existing “5/5 stress pass” measured arithmetic/current RSS, not a full
  Docling/agy/resource-contained batch. Release evidence must label exactly what
  was exercised.
- A 100+ file run is a lifecycle test: sequential ordering, cgroup release,
  disk cleanup, checkpoint/resume, and final artifact validation—not merely a
  loop that returns zero.
- No implementation can guarantee zero model semantic errors. The enforceable
  release claim is bounded resource behavior plus deterministic artifact/QA
  handling; semantic quality remains measured by QA and sample review.

## Requirements

### Functional

- Add an integration harness under
  `skill/pdf-vision-parser/scripts/tests/` that can run:
  - pure/unit tests;
  - local systemd containment/OOM/swap probes;
  - a tiny real agy PDF canary;
  - a representative long/scanned PDF;
  - a 100+ file folder lifecycle (real files, sequentially, with an explicit
    agy-session-launch budget and operator confirmation before costly runs).
- Add fault-injection commands that interrupt after prepare, after a slice,
  during QA, and during merge; rerun the same command and assert exact resume.
- Capture per-file/slice evidence: source/job ID, range, attempt, stage/unit,
  chosen DPI, prompt/PNG/output byte budgets, observed context tokens when
  available, memory high/max/peak, `memory.swap.max` proof plus current/peak
  telemetry, runtime, every disk-budget component before/after, QA status,
  output hash, owner lease, and cleanup result. Record provider-turn telemetry
  only if the installed agy exposes it; session-launch caps remain the
  enforceable invariant.
- Update skill/workflow help with the canonical batch command, prerequisites,
  16 GB policy, >200 MB handling, failure/resume procedure, unsupported-systemd
  stop behavior, explicit PDF-only safe-batch scope, and the distinction
  between semantic QA and resource safety.
- Update `install/README.md`; remove the stale “one agy session per file” claim
  and document the same file/folder supervisor, secure state/output roots, lock,
  sandbox, numeric limits, prune, and resume commands.
- Make dry-run print the planned slices/limits and refuse to imply success; it
  must not bypass the fail-closed preflight in a real run.

### Non-functional

- Tests must use real filesystem, PyMuPDF, systemd, and agy where claimed; no
  mocks/stubs that hide process, memory, or cleanup behavior.
- Full evidence is stored as bounded reports under `plans/reports/`; do not put
  source documents, credentials, or giant logs in git.
- Rollout has one canonical safe path. Do not retain an undocumented legacy
  uncapped folder mode as a fallback.
- The direct slash route is a release gate only when the installed agy hook is
  verified end-to-end; otherwise the workflow remains unexposed and operators
  must use the external supervisor command.

## Architecture

```text
unit → focused tests → systemd probes → tiny agy canary
     → long/large PDF canary → 100+ file lifecycle
     → fault/resume matrix → docs/help review → release decision
```

Release is **blocked** if any of these is false: cgroup fail-closed,
`memory.swap.max=0` capability proof, no orphan descendants, exact page/output
validation, atomic final artifact, bounded cleanup/ledger compaction, and
documented resume. A semantic QA warning is reported separately from a
resource-safety failure; sampled swap telemetry alone never substitutes for the
hard cgroup proof.

## File Inventory

| Action | Path | Test impact |
|---|---|---|
| Create | `skill/pdf-vision-parser/scripts/tests/test_integration_safe_batch.py` | End-to-end lifecycle runner |
| Create | Runtime fixture generators inside the integration test (no committed 100+ PDF corpus) | Reproducible PDF/fault inputs |
| Modify | `skill/pdf-vision-parser/SKILL.md` | Canonical safe operation docs |
| Modify | `skill/pdf-vision-parser/pdf-convert.workflow.md` | Slice/resource/resume workflow |
| Modify | `install/README.md` | Remove unsafe/stale one-session instructions |
| Modify | `install/install.sh` | Register the verified hook or keep the slash route unexposed |
| Modify | `run-folder.sh` help/output | Operator diagnostics |
| Create | `plans/reports/tester-{run-date}-pdf-convert-safe-batch.md` | Bounded release evidence |

## Tests Before

1. Add harness assertions for command prerequisites, report schema, and explicit
   “not runnable” status when agy/systemd/fixtures are absent.
2. Add invariant checks for sequence (`file_i` complete before `file_i+1`),
   terminal-success-or-failed-checkpoint semantics, global two-folder
   exclusion, capped supervisor with no per-file RSS trend, cgroup-empty gap,
   owner-lease orphan sweep after supervisor `SIGKILL`, effective cap,
   memory.events/peak/`swap.max`, exact 1↔0 page mapping, and cleanup/ledger
   state.
3. Add fault-injection checkpoints and a deterministic report comparison between
   interrupted/resumed and uninterrupted runs.
4. Add docs smoke checks for required commands, thresholds, and no legacy
   uncapped fallback wording.
5. Add direct slash dispatch, fast-path guard, sandbox repo/output/control
   sentinels, user-bus sibling escape, source mutation mid-slice, blank-page
   counting, canonical filename alias rejection, parser-accuracy compatibility,
   output-root portability, provenance/schema, quota/prune under the global
   lock, runtime-root deletion/reboot recovery, context-byte boundaries, and
   session-launch-budget tests.

## Refactor

1. Run unit/compile/shell checks and fix only regressions in the approved scope.
2. Run systemd probes and record exact local version/properties.
3. Run the smallest real agy canary, then two distinct large-file canaries:
   a real `>200,000,000`-byte ordinary-dimension PDF that selects 200 DPI, and
   an extreme-dimension fixture that exercises 150 DPI plus a one-page
   fail-closed overflow. Use an explicit operator-selected model/time budget.
4. Run the 100+ file lifecycle; if hardware/quota cannot support it, report
   the release as blocked rather than substituting a mock or claiming complete.
5. Update `SKILL.md` and workflow docs from observed flags/paths, not aspirational
   examples; include an emergency stop/resume runbook and the exact agy
   pre-dispatch hook registration if the installed CLI supports one. If it does
   not, document that the slash workflow remains unexposed and provide the
   external command instead of claiming hook-based safety.

## Tests After

- Execute the complete matrix and save a concise report with pass/fail/not-run,
  commands, hardware, agy version, systemd version, and resource metrics.
- Re-read every plan/phase file after any review edits and run the whole-plan
  consistency sweep before recommending implementation.
- Verify no source file exceeds the repository's 200-line guideline without an
  explicit split or rationale in the implementation review.

## Test Scenario Matrix

| Gate | Required evidence | Release condition |
|---|---|---|
| Unit/compile | All focused + existing tests | Pass |
| Resource backend | Real service, OOM, descendant, swap probes | Pass; otherwise hard stop |
| Tiny agy | Real one/two-slice PDF | Pass + valid atomic JSON |
| >200 MB / 200 DPI | Real `>200,000,000`-byte ordinary-dimension PDF + metrics | Pass; otherwise release blocked |
| Extreme 150 DPI | Extreme page whose 200-DPI estimate exceeds budget but 150-DPI fits | Pass with measured 150 DPI; otherwise release blocked |
| One-page fail-closed | Extreme page still over 150-DPI/page budget | Refuse before allocation; otherwise release blocked |
| Direct slash/file route | Verified hook→one-use token→supervisor, or workflow unexposed and external command required | Pass only with one of these outcomes |
| 100+ folder | Ordered real files + two-folder exclusion + cleanup gap + disk before/after excluding intentional final outputs | Pass; no parallel/orphan/retained snapshots |
| Supervisor lifetime | Own hard cap + flat per-file RSS/FD/unit counts | Pass; no controller accumulation |
| Context budget | 64 KiB prompt/32 MiB PNG/32 MiB output boundaries + token metric or explicit unavailable status | Pass; over-bound slices never launch |
| Session/time budget | Per-slice/file/batch agy-session reservations and wall-clock caps | Exhaustion checkpoints; no next launch beyond budget |
| Resume/faults | Interrupt/OOM/timeout/source mutation | Exact safe recovery |
| Disk/error inputs | low disk, corrupt/encrypted, collision | Fail loud, checkpoint intact |
| Sandbox | Repo/source/output/control sentinels + sibling escape | All denied/unchanged |
| Page/schema | 1↔0 boundaries, blank pages, v1/v2 golden output | Exact compatibility |
| Documentation | Command/threshold/limits match code | Pass |

## Function / Interface Checklist

- [ ] Integration runner records evidence without retaining giant logs in RAM.
- [ ] Release report distinguishes pass, fail, and not-run.
- [ ] Skill/workflow/install docs identify supervisor `--file`/`--folder` as the
  only safe PDF runtime and `run-folder.sh` as the folder launcher.
- [ ] Docs state non-PDF inputs are rejected by the safe PDF supervisor and do
  not silently fall back to an uncapped legacy route.
- [ ] Docs state >200 MB 200→150 DPI policy, context ceilings, and one-page/fail-closed path.
- [ ] Docs state cgroup absence stops execution and never runs uncapped.
- [ ] Resume instructions point to the exact folder command and checkpoint path.

## Dependency Map

Depends on all implementation phases. The release report feeds the post-plan
review and any follow-up issue; it must not silently alter approved thresholds.

## Implementation Steps

1. Write integration/fault/docs checks before running expensive canaries.
2. Execute focused tests, compile checks, and real resource probes.
3. Execute tiny, large, and 100+ file canaries with bounded observation.
4. Analyze failures, fix within scope, and rerun the affected gates.
5. Update operator docs and produce the release evidence report.

## Success Criteria

- [ ] All safety gates pass. A not-run >200 MB, real agy, or 100+ file gate is
  explicitly release-blocking and cannot be called complete.
- [ ] Real agy evidence confirms one fresh process per slice and no lingering
  descendants before the next file.
- [ ] >200 MB behavior is measured and documented, including any DPI reduction.
- [ ] Fault/resume and atomic-output invariants pass on real filesystems.
- [ ] Skill/workflow docs match executable behavior and contain no unsafe legacy
  instructions.

## Risk Assessment

| Risk | Impact | Mitigation |
|---|---|---|
| Long canary consumes quota/time | Incomplete evidence | Stage tiny → representative → 100+; explicit operator budget |
| Test fixture differs from user PDFs | False confidence | Include real scanned/large canary and report corpus limits |
| Docs drift after implementation | Unsafe operator behavior | Docs smoke check + command/help capture in release report |
| “Not run” mistaken for pass | Hidden production risk | Three-state report and release gate requiring explicit sign-off |

## Security Considerations

- Redact paths/credentials where reports leave the local workspace; never log
  environment secrets or full prompts.
- Keep fault tests confined to generated fixtures and a dedicated output root;
  never delete user directories during cleanup tests.

## Next Steps

After this phase, pause for user review of the plan/release gates before invoking
`/ck:cook`; implementation should not begin automatically.
