---
phase: 2
title: "Fail-Closed Supervisor & Per-File Isolation"
status: pending
priority: P1
effort: "1.5d"
dependencies: [1]
---

# Phase 2: Fail-Closed Supervisor & Per-File Isolation

## Overview

Replace the current shell retry loop and fail-open `systemd-run --scope` with a
thin launcher plus a deterministic supervisor. The long-lived supervisor and
every prepare, slice, QA, and merge command run as separate transient systemd
services with unique units, bounded memory/swap/tasks/time, and control-group
cleanup. If cgroup
containment, filesystem sandbox, interpreter dependencies, or agy executable
identity cannot be proven, file/folder mode stops before the first PDF.

## Context Links

- Plan: [plan.md](./plan.md)
- Current runner: `run-folder.sh:84-102`, `118-120`, `150-157`, `160-203`
- Current fail-open warning: `run-folder.sh:91-101`
- Current broad agy mounts: `run-folder.sh:147`, `154-157`
- Approved alternative: [brainstorm architecture report](../reports/brainstorm-260725-pdf-convert-sequential-batch-architecture.md)
- Systemd findings: [resource containment report](../reports/researcher-systemd-resource-260725.md)

## Key Insights

- A `systemd-run --scope` wrapper can return when its main process exits while
  descendants continue. A transient service with `ExitType=cgroup`,
  `KillMode=control-group`, retained pre-unload metrics, and post-exit verification is
  required. Verified locally: scope returned in 12 ms with a detached 3-second
  child still alive; the service form waited 2021 ms for a detached 2-second
  child and left none.
- The local `agy` shim may create an outer cgroup. The supervisor must resolve a
  configured real binary (or prove the shim remains inside the service cgroup)
  and record the observed cgroup path; guessing is unsafe.
- `|| true`, non-empty-output checks, `tail -n1` manifest capture, and a global
  retry loop hide failures. Exit status and structured status files become the
  only progression signals.

## Requirements

### Functional

- Add `skill/pdf-vision-parser/scripts/lib/resource_service.py` with:
  - fail-closed capability probe;
  - owner-scoped transient slice and unique service-unit creation;
  - slice/service `MemoryHigh`, `MemoryMax`, `MemorySwapMax=0`, `TasksMax`,
    `RuntimeMaxSec`, `ExitType=cgroup`, `KillMode=control-group`, and
    `OOMPolicy=kill` properties;
  - explicit lifecycle: start without auto-collect, wait/poll until the full
    cgroup exits, sample unit result plus cgroup events/peak/swap/effective
    ancestor limits while evidence still exists, then stop/reset/unload;
  - bounded private stdout/stderr, exit/timeout/OOM classification, cgroup path,
    descendant/owned-unit verification, and metrics persisted before unload.
- Add `skill/pdf-vision-parser/scripts/batch_supervisor.py` as the single owner
  of `--file`/`--folder` ordering, locks, signal handling, global agy-session-launch and
  runtime budgets, retry limits, output root, and checkpoint transitions. Keep
  `run-folder.sh` as argument/env validation plus a fail-closed launch of the
  capped supervisor service in `--folder` mode. File-mode dispatch uses that
  identical launcher contract; an already-verified supervisor invocation is
  detected by an unforgeable cgroup/unit check, not an environment flag alone.
- The launcher must never `exec` the Python supervisor directly: it starts a
  transient supervisor **service** with `ExitType=cgroup`, the supervisor cap,
  `MemorySwapMax=0`, `TasksMax`, and `RuntimeMaxSec`, then waits for its result.
  Each worker unit carries `BindsTo=`/equivalent owner dependency on that
  supervisor unit so an intentional supervisor stop requests worker teardown.
- Add `pdf_convert_dispatch.py` as the executable dispatcher used by a verified
  agy pre-dispatch hook. It validates the one-use token and invokes supervisor
  `--file`; the Markdown workflow itself is explicitly non-authoritative. The
  installer registers/exposes the workflow only after this hook is verified;
  otherwise it leaves the slash route disabled and prints the exact external
  command. Add an enforced unsupervised-PDF guard in preparation/render entry
  points so a stale workflow cannot continue inline.
- Enumerate PDFs with null-safe filesystem APIs, deterministic order, collision-
  safe job IDs, canonical real paths/inodes, and a pinned raw-filename byte
  order (`os.fsencode`, not locale-dependent collation). Snapshot the queue at
  batch start so files added later cannot change the active run.
  Hold one user-wide `flock` under `$XDG_RUNTIME_DIR/pdf-convert/locks/` for the
  entire batch plus a job/output lock; kernel FD release handles crashes without
  heuristic stale-lock deletion. Never start the next file until the
  previous service is collected, its cgroup is empty, and its transient files
  are either removed (success) or checkpointed (failure).
- Treat `--add-dir` as workspace discovery, not a security boundary. Run agy in
  an OS/systemd sandbox with only slice PNGs read-only and a dedicated
  model-output/log directory writable. Make repository code, source PDF,
  supervisor control state, canonical pages, input folder, user systemd bus,
  and final output inaccessible; the supervisor alone promotes output.
- The implementation must emit and test an explicit property/mount matrix.
  **Required boundary properties** are `ProtectSystem=strict`,
  `ProtectHome=tmpfs`, `PrivateTmp=yes`, `NoNewPrivileges=yes`,
  `ProtectKernelTunables=yes`, `ProtectControlGroups=yes`, `RestrictSUIDSGID=yes`,
  `LockPersonality=yes`, `UMask=0077`, a dedicated `WorkingDirectory`,
  zero effective/ambient capabilities, exact
  `ReadOnlyPaths`/`BindReadOnlyPaths` for PNG/auth, `ReadWritePaths` only for
  model-output/log, and `InaccessiblePaths` for repository/source/input/state/
  canonical/output and the user systemd bus. `PrivateDevices`,
  `ProtectKernelModules`, `ProtectKernelLogs`, and an explicit
  `CapabilityBoundingSet` are **optional hardening properties** in a user
  manager: probe them, use them when accepted, and require an equivalent
  device/kernel/capability sentinel proof when rejected. If the required
  boundary or equivalent proof cannot be verified, preflight fails; a rejected
  redundant hardening flag alone does not make every safe run impossible.
- Prefer agy's `--sandbox`. If unattended writes still require
  `--dangerously-skip-permissions`, permit it only inside the verified OS
  sandbox and fail closed if sentinel files outside the slice are writable.
- Use a bounded retry count per slice (default 3), optional model fallback, and
  backoff without repeating completed slices or the whole document.
- Enforce the finite policy budgets before each service: 3 fresh agy-session
  launches per slice, 256 launches per file, 10,000 launches per batch, 6
  hours per file, and 72 hours per batch by default. A reserved launch is
  consumed even when a model process times out; provider turns are recorded
  only when agy telemetry exposes them. Exhaustion writes a checkpoint and
  prevents the next launch.
- In folder mode, a file-level model/content failure becomes terminal only
  after its bounded attempts, durable checkpoint, bounded log retention, and
  empty-cgroup/cleanup checks; the default then records `failed` and advances
  to the next file. Any safety-invariant failure (resource backend, sandbox,
  stale/escaped unit, disk reserve, state corruption) aborts the entire batch.
  `--fail-fast` may stop on the first terminal file failure, but can never skip
  cleanup or containment verification.
- Invoke agy in print mode without `--continue`, `-c`, or `--conversation`;
  verify this contract against the installed CLI version. Use a unique bounded
  `--log-file` per slice so conversation/log history cannot accumulate across
  workers.
- Preflight the exact Python interpreter and required modules; remove all
  runtime `pip install`/interpreter fallback behavior. Preflight a minimal
  secret-safe agy environment allowlist (`HOME`/XDG auth config, PATH, locale,
  CA roots as actually required), bind auth/config read-only, and never dump it.
- Before acquiring work, validate that `XDG_RUNTIME_DIR` exists, is owned by
  the user, has mode 0700 (or a private descendant with that guarantee), and is
  writable. If it is unset/unwritable, stop with remediation text—never choose
  `/tmp` or a shared directory.
- Resolve `PDF_STATE_ROOT` and `PDF_OUTPUT_DIR` to canonical absolute paths
  before opening locks; reject symlinks/foreign ownership, ensure job/output
  roots are confined, and create them with the documented restrictive modes.

### Non-functional

- No code path in the **safe PDF supervisor** invokes an uncapped command. Missing systemd user service,
  unsupported properties, failed cgroup probe, or unresolved agy binary is a
  deterministic preflight error with remediation text.
- Every service is synchronously supervised until its entire cgroup reaches a
  terminal/empty state; signal traps mark the current unit aborted and request
  control-group termination before returning.
- Supervisor logs are line-oriented and include job ID, slice ID, attempt,
  service unit, cap, and outcome; secrets and full prompts are excluded.
- Stream child stdout/stderr directly to bounded per-slice files; never use an
  unbounded `capture_output` buffer. After a file completes, retain only batch
  summary counters and artifact identity in the supervisor process.
- Enforce log/model-output byte and file-count budgets with service file-size
  limits (16 MiB log, 32 MiB slice output, 64 files) plus a supervisor watchdog
  over the only writable directory. Crossing
  either budget terminates the cgroup; never truncate an actively written file
  and continue as if the model result were complete.
- Freeze request-context guards in the policy: prompt UTF-8 ≤64 KiB, total PNG
  encoded bytes per slice ≤32 MiB, slice model output ≤32 MiB, and an estimated
  visual-context ceiling of 64,000 tokens when the installed agy exposes a
  token metric. The byte/pixel guard is authoritative when no token metric is
  exposed; record that limitation explicitly and reject any over-bound slice.
- Swap safety is proven by verifying the worker cgroup's `memory.swap.max == 0`
  and `memory.swap.current == 0` at start/end; record `memory.swap.peak` when
  available, but never treat periodic samples as proof of zero swap. This is
  distinct from noisy host-global swap telemetry shared with unrelated
  processes.
- Control manifests/status live in the persistent supervisor-only root and are
  inaccessible to the agy service; only untrusted page files cross the boundary
  and they are revalidated before promotion.

## Architecture

```text
run-folder.sh / slash dispatch (thin launchers)
  └─ capped supervisor service: batch_supervisor.py
       ├─ global flock + source snapshot + validate final artifact/provenance
       ├─ prepare service (metadata only)
       ├─ for each pending slice:
       │    render service → empty cgroup
       │    fresh agy service → empty cgroup
       │    QA service → atomic page commit
       ├─ merge/validate service
       └─ cleanup + cgroup-empty assertion
```

`resource_service.py` must use a transient **service**, not a scope. Start a unique
bounded unit name (`pdfc-<owner>-<jobhash>-s<range>-a<attempt>-<stage>`, ≤63 ASCII
characters) without auto-collection, retain it until results/metrics are read,
then explicitly stop/reset/unload. `ExitType=cgroup` and an active-state poll
cover inherited descendants; a sandbox that hides the user systemd bus prevents
model-launched sibling units. Before advancing, reject any unexpected owned
`pdfc-*` unit. `PDF_AGY_BIN` pins `agy.real`; an opaque shim is rejected unless
its executable and containment probes pass.

Create/verify the transient owner slice before the supervisor service and set
`Slice=pdfc-<owner>.slice` on the supervisor and every stage unit. The slice's
aggregate cap is the host-safe cap; only one stage worker may be active, and
each worker's individual cap must fit beneath the aggregate guard band.

Every run writes an owner nonce/lease (boot ID, supervisor unit, heartbeat,
source/job IDs) atomically in the persistent state root. While holding the
user-wide lock, startup sweeps only units whose name/description and lease
match the prior owner, waits for their cgroups to empty, and removes abandoned
leases. A fresh lease/heartbeat is never killed; an active unit with no valid
owner proof, or a stopped unit whose cgroup cannot be proven empty, causes a
fail-closed startup. The supervisor launcher and this sweep are the recovery
boundary after `SIGKILL`, segfault, logout, or reboot—not a heuristic stale-lock
delete.

The supervisor service has its own frozen cap and owns the global lock. Worker
limits subtract the supervisor cap and finite ancestor usage from available
headroom. If the supervisor is OOM-killed or otherwise disappears, worker
`RuntimeMaxSec` remains a hard bound; a later launcher detects the still-active
owned unit and refuses to overlap it until verified cleanup.

## File Inventory

| Action | Path | Test impact |
|---|---|---|
| Modify | `run-folder.sh` | Launcher contract and fail-fast CLI tests |
| Modify | `skill/pdf-vision-parser/SKILL.md` | Document hook requirement and PDF-only safe route |
| Modify | `skill/pdf-vision-parser/pdf-convert.workflow.md` | Call dispatcher; no inline PDF vision |
| Modify | `install/install.sh` | Register hook or leave `/pdf-convert` unexposed when unsupported |
| Create | `skill/pdf-vision-parser/scripts/pdf_convert_dispatch.py` | Hook/token/external-command boundary |
| Modify | `skill/pdf-vision-parser/scripts/prepare_native_workspace.sh` | Reject unsupervised PDF preprocessing |
| Create | `skill/pdf-vision-parser/scripts/lib/resource_service.py` | Real local systemd probe/limit tests |
| Create | `skill/pdf-vision-parser/scripts/batch_supervisor.py` | Ordering, lock, signal, retry tests |
| Create | `skill/pdf-vision-parser/scripts/tests/test_resource_service.py` | cgroup containment/OOM/swap tests |
| Create | `skill/pdf-vision-parser/scripts/tests/test_batch_supervisor.py` | state-machine and sequencing tests |
| Modify | `skill/pdf-vision-parser/scripts/lib/__init__.py` | Stable imports only |

## Tests Before

1. Add a real harmless service probe that launches a short-lived process and a
   detached descendant, then asserts lifecycle polling/cleanup does not advance
   until both are gone and metrics remain readable before unload.
2. Add a real cgroup OOM test with a tiny cap. The integration harness may mark
  it not runnable when systemd is unavailable, but production invocation must
  fail closed; assert non-zero/OOM classification, `memory.swap.max=0`, and
  the explicit no-swap evidence rule.
3. Add supervisor state-machine tests for the pinned filesystem-byte ordering,
   a queue snapshot that ignores later folder additions, lock contention,
   source mutation, existing valid output, partial output, SIGTERM, timeout,
   and max-attempt exhaustion.
4. Add a shell smoke test proving `run-folder.sh` propagates a supervisor exit
   code, starts a transient supervisor service rather than a direct Python
   process, and never prints an uncapped fallback path.
5. Add two-different-folder/hardlink/output races, direct `/pdf-convert`
  dispatch failure/refusal, real agy hook canary, and installer migration tests
  proving a no-hook install removes only the repo-owned workflow symlink while
  leaving foreign workflow files untouched. Also test the external-write
  sentinel, user-bus sibling escape attempt,
  global session-launch/runtime budget, Python/module/auth preflight, stale-unit tests,
  owner-lease orphan sweep after supervisor `SIGKILL`, and unset/unwritable
  `XDG_RUNTIME_DIR` tests. Assert every sandbox property/mount in the matrix,
  not merely one writable sentinel.

## Refactor

1. Implement capability probing and service lifecycle in `resource_service.py`;
   fail if any required property is rejected or cgroup accounting is absent.
2. Move file enumeration, model preflight, preparation invocation, and retries
   into `batch_supervisor.py`; remove duplicate orchestration from the shell.
3. Resolve `agy` once, prefer an explicit real binary, store its path/hash, and
   build the minimal authenticated environment plus OS filesystem/bus sandbox.
4. Add signal-safe `finally` cleanup that stops/collects the current unit and
   verifies no descendant/cgroup remains before returning.

## Tests After

- Run focused Python tests and shell syntax checks.
- On the current Linux host, run the real service, OOM, descendant, sandbox,
  lock, and metrics probes. The first real per-slice agy canary waits for Phase
  3, after the slice renderer/prompt contract exists.
- If a host lacks required systemd support, mark the integration test
  **not runnable** and verify that production invocation fails closed.

## Test Scenario Matrix

| Scenario | Expected result |
|---|---|
| systemd missing/unsupported property | Stop before prepare; actionable error |
| cgroup probe sees outer/incorrect path | Stop; no agy request |
| worker exceeds MemoryMax | Worker OOM; checkpoint retained; next file starts only after terminal cleanup policy |
| file exhausts semantic/model attempts | Terminal failed checkpoint; next file only after cgroup/cleanup checks |
| supervisor exceeds its cap | Supervisor OOM; worker remains time-bounded; new batch rejects stale unit |
| worker times out | Group terminated/collected; bounded retry or fail |
| descendant sleeps after main exits | Service wait/cleanup blocks and then removes it |
| agy command contains continue/conversation flag | Preflight/command builder rejects it |
| agy emits a very large log | Streamed/rotated file stays bounded; supervisor RSS stable |
| swap peak file unavailable | Hard `memory.swap.max=0` proof recorded; sampled telemetry never claimed as peak proof |
| supervisor SIGKILL with worker alive | New invocation sweeps owner-scoped unit and cannot start a worker before cgroup empty |
| runtime root missing/unwritable | Preflight stop; no shared-temp fallback |
| context byte/token boundary | Over-limit slice rejected before agy; boundary evidence recorded |
| second folder invocation | Lock rejection; first run unaffected |
| hardlink/source alias in another folder | Global/job lock rejects overlap |
| supervisor crash | Kernel releases flock; durable checkpoint remains; next startup sweeps owner units before any worker |
| model writes repo/output/control sentinel | OS sandbox denies it; job fails if not |
| model tries user systemd sibling | Bus hidden/attempt denied; no owned unit remains |
| SIGINT during slice | Current slice marked aborted; no orphan process |
| valid output from same source/policy | Skip safely |
| stale output/source mutation | Quarantine or rebuild; never skip |

## Function / Interface Checklist

- [ ] `preflight_resource_backend()` is fail-closed and returns evidence.
- [ ] `run_in_service(command, limits, unit, workspace)` waits/collects the full group.
- [ ] `resolve_agy_binary()` cannot silently select an opaque escaping shim.
- [ ] `enumerate_pdfs()` is null-safe and deterministic.
- [ ] `acquire_global_and_job_locks()` serializes all supervisors/aliases.
- [ ] `build_sandbox()` exposes only read-only PNG and writable model-output/log.
- [ ] `run_job()` enforces one active file and one active slice.
- [ ] `launch_supervisor_service()` proves the long-lived controller is capped.
- [ ] `stop_current_unit()` is idempotent and signal-safe.

## Dependency Map

Depends on Phase 1 contracts. Phase 3 supplies the slice/render commands that
the supervisor invokes. Phase 4 supplies QA/merge validators and cleanup rules.
Phase 5 runs the full supervisor against real files.

## Implementation Steps

1. Write the systemd and supervisor tests first; make integration tests opt-in
   only where the host capability is present.
2. Implement `resource_service.py`, including metrics collection and descendant
   checks, then run the probes independently.
3. Implement `batch_supervisor.py` around the Phase 1 state contracts.
4. Reduce `run-folder.sh` to a safe launcher and update help/error messages.
5. Replace the workflow's inline vision instructions with the dispatcher call;
   document that the workflow cannot provide a security boundary without the
   verified agy pre-dispatch hook.
6. Verify that every subprocess call is under `run_in_service()` and that no
   `|| true`/uncapped branch remains.

## Success Criteria

- [ ] Preflight refuses an intentionally disabled/unavailable cgroup backend.
- [ ] Real OOM/timeout/descendant tests show bounded failure and no orphan.
- [ ] Two dummy-job services prove global sequencing; two different folders
  cannot create overlapping workers.
- [ ] No command path can execute agy outside a verified transient service.
- [ ] A 100+ fixture run keeps supervisor `memory.peak` below its hard cap and
  shows no per-file growth trend beyond a documented tolerance.
- [ ] A `SIGKILL`ed supervisor cannot be followed by a new worker until the
  owner-scoped orphan sweep proves every prior cgroup empty.

## Risk Assessment

| Risk | Impact | Mitigation |
|---|---|---|
| User systemd session ends | Interrupted batch | Persist checkpoint; report exact resume command |
| agy shim changes upstream | Containment bypass | Binary hash/path + cgroup probe; fail closed on mismatch |
| systemd property differs by distro | False rejection or unsafe run | Capability probe + versioned diagnostics; never downgrade silently |
| Long service logs consume disk/context | Resource pressure | Bounded log files, no prompt echo, per-slice summaries |

## Security Considerations

- Use unique unit names derived from an allowlisted job ID; do not interpolate
  arbitrary filenames into systemd properties or shell code.
- Pass arguments as arrays/quoted argv, never `eval`; restrict agy filesystem
  mounts and cleanup roots.
- Treat source PDFs and model output as untrusted text; status files are not
  executable instructions.

## Next Steps

Once the isolation probes pass, Phase 3 can render and process fixed slices in
fresh services without reintroducing a whole-file agy context.
