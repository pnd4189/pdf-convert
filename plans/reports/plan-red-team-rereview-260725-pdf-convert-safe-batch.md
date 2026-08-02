# Safe Batch Plan Re-review

## Scope and verdict

Reviewed only `plan.md` and `phase-01` through `phase-05` after the revision.
The previously reported entry-point, cross-folder lock, sandbox intent, offline
PDF parser compatibility, 1-based/0-based mapping, decimal-MB threshold,
measurable cgroup fields, atomic writer inventory, retained service metrics,
sibling-unit test, streaming `full_markdown`, immutable page versions, and hard
release-gate wording are now explicitly addressed in the plan.

**Blockers remain:** the crash/orphan-unit path and long-run disk lifecycle are
not yet specified tightly enough to support the stated “no overlap” and “100+
file” guarantees.

## Remaining blocking findings

### B1 — Supervisor crash can release the global lock while a worker service survives

- **Severity:** Critical (process/RAM overlap).
- **Location:** `phase-02:69-73,127-134,187-205`; `plan.md:90-96`.
- **Problem:** The plan correctly uses a user-wide `flock`, but its crash scenario
  only promises “kernel releases flock; durable checkpoint remains” (`phase-02:200`).
  A supervisor killed with `SIGKILL`, segfault, or host-side termination cannot
  execute `finally` cleanup; its transient `pdfc-*` service may therefore remain
  active after the lock is released. A new supervisor can acquire the lock and
  start another worker, violating the no-overlap/one-process-tree guarantee.
  “Stale-unit tests” (`phase-02:165`) and rejecting unexpected units before
  advancing (`phase-02:132`) do not specify startup recovery or the expected
  result for this case.
- **Fix:** Make every supervisor startup, while holding the global lock, perform
  an ownership-scoped orphan-unit sweep. Stop/reset/collect units carrying the
  prior run's owner/lease marker and verify their cgroups are empty; otherwise
  fail closed without starting a file. Persist an owner nonce so a stale sweep
  cannot kill an unrelated unit. Add a real test that SIGKILLs the supervisor
  while a child sleeps, launches a second invocation, and proves no worker starts
  until the first cgroup is gone.

### B2 — Source snapshots and completed control state have no bounded lifecycle

- **Severity:** High (disk accumulation/data recovery).
- **Location:** `phase-01:50-52,68-75,97-105,120-138`; `phase-04:89-97`;
  `phase-05:104-108,140-151`.
- **Problem:** The plan requires an immutable per-job source snapshot and puts
  checkpoint/control state under persistent `XDG_STATE_HOME`, but only names
  PNGs, `.part` files, and slice workspaces for successful cleanup. It does not
  state where the source snapshot lives, when it is deleted after a successful
  sidecar commit, or how completed manifests/status/provenance are compacted.
  The failure quota (`source snapshot size + 2 GiB` per job, 20 GiB globally)
  bounds failed retention but does not bound 100+ successful jobs. A folder of
  large PDFs can consequently accumulate one full snapshot plus control files
  per input, and the stated free-space check only mentions active-slice bytes.
- **Fix:** Define snapshot storage and lifecycle explicitly: preflight space for
  the snapshot plus worst-case output/sidecar, delete the full snapshot and
  transient completed state only after the final commit marker is durable, and
  retain a hash/metadata-only record. For failures, retain the snapshot only
  until resumability is no longer needed and apply the global quota. Add a real
  100+ sequential run that records disk before/after (excluding intentional final
  outputs) and a restart test after runtime cleanup.

## High-priority remaining findings

### H1 — The swap evidence fallback cannot prove the stated zero-swap invariant

- **Severity:** High (resource measurement/portability).
- **Location:** `phase-01:97-105`; `phase-02:55-59,106-108`; `phase-05:106-108,140-145`.
- **Problem:** A successful worker requires cgroup swap current/peak zero, but
  the service layer permits bounded periodic samples when
  `memory.swap.peak` is unavailable. A sample can miss a transient charge, so
  the evidence is weaker than the guarantee claimed in `plan.md:94-96`.
- **Fix:** Either fail closed unless the cgroup exposes a reliable peak/event
  counter, or make `MemorySwapMax=0` capability proof the invariant and record
  that proof separately from sampled telemetry. Add a kernel-without-peak test
  with an explicit pass/fail rule; never label sampled absence as measured zero.

### H2 — “Context budget” has no frozen token/byte limit or release measurement

- **Severity:** High (context/quality and retry pressure).
- **Location:** `phase-01:81-84,120-138`; `phase-02:82-87,101-108`;
  `phase-03:83-99,112-124`; `phase-05:106-108,140-151`.
- **Problem:** The plan bounds pixels, page markdown, logs, and file count and
  says the slice budget covers prompt size, but it never defines a numeric
  prompt/image-token ceiling or how the installed agy reports/validates it.
  A page can be under the 20M-pixel limit yet exceed model context, causing
  repeated bounded retries or a quality failure that is not distinguished from
  a resource failure.
- **Fix:** Freeze a conservative prompt/image-token (or equivalent encoded-byte)
  limit, include it in the policy fingerprint, reject a slice before launch when
  its estimate exceeds the limit, and capture the selected/observed context
  metric in the canary report. Add exact boundary tests for one-page and
  multi-page slices.

### H3 — The >200 MB release evidence can still miss the 150-DPI/fail-closed path

- **Severity:** High (release confidence).
- **Location:** `phase-03:168-179`; `phase-05:120-125,140-151,177-184`.
- **Problem:** Phase 3 permits “a real >200 MB PDF (or a valid padded copy with
  identical page structure),” while Phase 5 describes one combined
  “>200 MB/large-page canary.” A padded text PDF proves the decimal byte
  classifier and may never exceed the pixel budget; a huge-page PDF below the
  byte threshold does not prove the >200 MB branch. The release matrix does not
  require both the 200-DPI selection and a real 150-DPI/one-page/fail outcome.
- **Fix:** Make these separate mandatory gates: (1) a >200,000,000-byte fixture
  that exercises 200 DPI, and (2) an extreme-dimension/pixel fixture that
  deterministically exercises 150 DPI and the one-page fail-closed branch under
  cgroup/disk limits. A padded copy may supplement, not replace, the latter.

### H4 — Disk headroom formula omits snapshot, final artifact, and persistent-state growth

- **Severity:** High (low-disk failure during large files).
- **Location:** `plan.md:124-138`; `phase-03:83-99,234-241`; `phase-04:93-97`.
- **Problem:** The only explicit free-space rule is
  `max(5 GiB, 3 × estimated active-slice bytes)`. It does not include the
  immutable source snapshot, worst-case streamed final JSON/provenance, page
  version/status files, or already-retained failed checkpoints. For a very large
  PDF, the snapshot or final artifact can exceed the reserved headroom even when
  the active PNG slice is small.
- **Fix:** Define a single disk budget equation covering source snapshot,
  active slice, worst-case output/sidecar, state/log quota already consumed, and
  a recovery reserve. Check it before snapshot/render/merge and stop before any
  allocation that would cross the bound. Record each component in per-file
  evidence and test near-full-disk plus a large-output merge.

## Medium / specification gaps worth closing

### M1 — Prune concurrency is not tied to the global lock

- **Severity:** Medium (race/data loss).
- **Location:** `phase-04:93-97,150-152,187-191`; `phase-02:69-73`.
- **Problem:** An operator prune command is required, but the plan never says it
  acquires the same user-wide lock or excludes active job roots. A concurrent
  prune could delete a checkpoint/page version while the supervisor is reading
  or promoting it.
- **Fix:** Require prune to acquire the global lock, skip active owner leases,
  and report retained/deleted bytes. Add a concurrent-prune test.

### M2 — Runtime-root loss after reboot/interruption lacks an explicit recovery rule

- **Severity:** Medium (resume correctness).
- **Location:** `phase-01:73-75`; `phase-02:118-124`; `phase-04:103-121`.
- **Problem:** PNG/temp/log data is intentionally placed under
  `XDG_RUNTIME_DIR` and is not durable across reboot, while persistent status can
  still say a slice is running/pending. The plan does not state whether missing
  runtime artifacts are regenerated from the source snapshot or mark the slice
  aborted before resume.
- **Fix:** On startup, reconcile persistent status with runtime roots: missing
  artifacts must transition to `pending/aborted` and re-render from the immutable
  snapshot, never be treated as complete. Add a test that deletes the runtime
  root between attempts and resumes safely.

### M3 — Stage service boundaries and budgets remain ambiguous

- **Severity:** Medium (measurement/peak attribution).
- **Location:** `phase-01:132-134`; `phase-02:118-123`; `phase-03:161-164`.
- **Problem:** The architecture places `render → fresh agy → status` inside one
  `resource_service.run(...)`, while the defaults define separate render and
  vision task/runtime limits and Phase 2 says every command has its own service.
  It is unclear whether render and agy share one cap/unit or are separate units;
  either choice changes peak-memory attribution and cleanup semantics.
- **Fix:** Specify separate render/agy units (with stage-specific caps) or
  explicitly choose one combined unit/cap and prove sequential resource release.
  The acceptance report must identify stage/unit boundaries and peak metrics.

### M4 — Runtime lock path needs an explicit unset/unwritable failure contract

- **Severity:** Medium (deployment portability).
- **Location:** `phase-01:73-75`; `phase-02:69-70,93-97`; `phase-05:104-108`.
- **Problem:** The mandatory global lock uses `$XDG_RUNTIME_DIR` without a
  fallback or a stated preflight rule. Shell/cron/container invocations may have
  it unset or point to an unwritable/non-private directory; silently choosing a
  broad temporary path would reintroduce lock races.
- **Fix:** Require a private, writable runtime root (or fail closed with a
  remediation message), validate owner/mode, and add an unset/unwritable test.

## Earlier critical findings: resolution check

| Earlier finding | Re-review result |
|---|---|
| Supervisor-only PDF entry | Resolved in `plan.md:39-44`, `phase-02:64-66`, `phase-03:79-81`; direct dispatch/guard tests are listed. |
| Cross-folder/global lock | Resolved in `plan.md:92-93`, `phase-02:69-73,158-165`, `phase-05:106-108`. B1 is the remaining crash-recovery hole. |
| OS sandbox and sibling escape | Explicit sandbox/bus denial and sentinel tests in `phase-02:74-81,127-134,201-202`; require the concrete property matrix during implementation. |
| Offline-only PDF Docling route | Resolved in `plan.md:74-76`, `phase-03:53-58,163-164`, `phase-05:113-116`. |
| 1-based source → 0-based ADE mapping | Resolved in `phase-01:47-49`, `phase-03:67-70`, `phase-05:107-108,150-151`. |
| Decimal 200 MB | Resolved in `plan.md:79-86`, `phase-03:91-94,144-146`. |
| Measurable cgroup limits | Substantially resolved in `phase-01:97-105`, `phase-02:55-59,106-108`, `phase-05:106-108`; H1 remains for missing peak telemetry. |
| Atomic writers/service metrics | Resolved in `phase-01:68-72`, `phase-02:55-59,127-130`, `phase-04:68-88`. |
| Streaming full_markdown | Resolved in `phase-04:68-79,147-149,198-200`. |
| Immutable page commits | Resolved in `phase-04:117-121,150-152,188`. |
| Real release gates | Resolved in `phase-05:14-19,140-151,177-184`; H3 narrows the required fixture evidence. |

## Recommended order

1. Specify orphan-service recovery before claiming the global lock is a complete
   process boundary (B1).
2. Freeze snapshot/completed-state deletion and the full disk-budget equation
   before running a 100+ file batch (B2, H4).
3. Add separate >200 MB and extreme-pixel release fixtures, then freeze the
   context-token and swap evidence rules (H1–H3).
4. Tie prune/reboot recovery to the lock/state machine and clarify stage units
   and runtime-root preflight (M1–M4).

## Status

**Status:** DONE_WITH_CONCERNS
**Summary:** Re-review completed; most prior blockers are explicitly addressed, but B1 and B2 remain release-blocking for the claimed no-overlap and 100+ sequential disk-safety guarantees.
**Concerns/Blockers:** Resolve B1/B2 and the H1–H4 acceptance gaps before implementation or release approval.
