# Plan Red-Team Review

## Code Review Summary

### Scope

- Files: `plans/260725-2203-pdf-convert-safe-batch/plan.md` and `phase-01` through `phase-05`.
- Evidence: current `run-folder.sh`, `prepare_native_workspace.sh`, `step1.5_render_pages.py`, `step1_docling_parse.py`, `step2.75_qa_sweep.py`, `step3_merge.py`, the public skill/workflow contract, existing tests, and the local systemd research report.
- Focus: contradiction and scope audit against the six defaults in `plan.md:65-77`; resource containment, resume/atomicity, compatibility, and acceptance-test completeness.
- Scout findings: direct slash-command bypass, two uncapped `agy` fallback paths, zero/one-based page-ID mismatch risk, and a PDF parser contract used by existing accuracy tests.

### Overall Assessment

**BLOCKED for implementation as written.** The plan has a sound high-level direction, but several promises are not enforceable by the listed files/tests. In particular, a user can still enter the PDF path outside the supervisor, separate folder invocations can overlap, and the model is still granted repository/output access. There are also unresolved public page-number and PDF-parser compatibility contracts.

## Critical Issues

### C1 — The direct `/pdf-convert` path is an uncontained bypass

- **Path/section:** `plan.md:39-41`, `phase-02:68-76,184-190`, `phase-05:57-61`.
- **Evidence:** The current skill explicitly executes `prepare_native_workspace.sh` and a native vision loop (`skill/pdf-vision-parser/SKILL.md:21-35`); only `run-folder.sh` is planned as a launcher change. The plan never adds an executable gate in the slash-command dispatcher that refuses/reroutes large PDFs.
- **Impact:** A user can invoke `/pdf-convert <large.pdf>` and run an interactive agy session outside the verified transient service, contradicting “no command path” and the hard-stop cgroup default.
- **Fix:** Choose one enforceable contract: route every PDF through a supervisor entry point, or make the slash path fail before any render/model call and print the exact safe command. Add an end-to-end test that invokes the slash path and proves no agy process starts outside the service. Do not rely on documentation wording alone.

### C2 — Per-folder locking does not prevent unsafe concurrent batches

- **Path/section:** `phase-02:58-61,144-156`; `plan.md:20-31,81-84`.
- **Evidence:** The plan requires only a “per-folder lock.” Two different folders can therefore each start a service with near-cap memory; `MemoryMax` is calculated per worker, not as a host-wide budget.
- **Impact:** The six-default sequential safety claim is false across concurrent invocations; aggregate memory can exhaust the host even when each cgroup individually stays below its cap.
- **Fix:** Hold a single host/user batch lock for the full run, or put all worker units under a shared parent slice with an enforced aggregate `MemoryMax`/`TasksMax`. Add a test launching two different folders and assert the second is rejected/queued before any worker starts.

### C3 — The proposed agy workspace is still an excessive write/read trust boundary

- **Path/section:** `phase-02:62-64,92-97`; `phase-03:204-211`.
- **Evidence:** The current launcher grants `--add-dir "$REPO_DIR"`, the input folder, `/tmp`, and the final output directory (`run-folder.sh:150-157`) while also using `--dangerously-skip-permissions`. The plan removes the input-folder/tmp mounts but still explicitly allows the repository, current workspace, and output path.
- **Impact:** A model session can alter source code, read unrelated repository secrets, or write/replace final artifacts before supervisor validation. A cgroup is not a filesystem authorization boundary.
- **Fix:** Mount only the current slice workspace, ideally with a separate model-writable `md` subdirectory; keep source, repository, canonical page store, and final output outside agy's writable dirs. Have the supervisor perform promotion/merge. Add sentinel tests proving the model cannot modify a repo/input/final-output file.

### C4 — `step1_docling_parse.py` PDF refusal silently breaks an existing exported test/tool contract

- **Path/section:** `phase-03:53-54,107-115,128-137`.
- **Evidence:** `skill/pdf-vision-parser/scripts/tests/test_accuracy_gate.py:52-69` directly invokes `step1_docling_parse.py` for the PDF corpus; current parser accepts PDFs (`step1_docling_parse.py:157-182`). The file inventory does not modify `test_accuracy_gate.py` or define a compatibility flag.
- **Impact:** The plan's “PDF always vision-only” runtime default becomes an unintended breaking change to the parser/accuracy gate, and Phase 4's instruction to run existing accuracy tests becomes contradictory.
- **Fix:** Keep the low-level parser callable for offline accuracy tooling and make the supervisor's PDF route never call it, or add an explicit `--allow-pdf-analysis` compatibility mode and update/test every caller. State whether the direct CLI is public and add a regression test.

### C5 — Page identity contract can corrupt every slice at the boundary

- **Path/section:** `phase-01:41-46,64-72,96-103`; `phase-03:45-64,162-169`; `phase-04:46-68`.
- **Evidence:** The plan defines source ranges as 1-based, while the published contract requires `page_0.md ↔ 0001.png` and ADE `page_number` zero-based (`SKILL.md:31-34`, `pdf-convert.workflow.md:58-60`, `ade_prompt_vision.txt:1`). Current QA converts `page_N` to a 1-based manifest page with `page_num(f)+1` (`step2.75_qa_sweep.py:185-199`). No phase defines the source-page-to-markdown-page mapping in the manifest or validator.
- **Impact:** A plausible implementation can render page 1 into `page_1.md`, reject valid page 0, or merge a slice with a one-page gap/duplicate while all counts still match.
- **Fix:** Freeze two explicit fields (`source_page_start/end` 1-based and `page_id` 0-based), preserve the existing ADE schema, and add first/middle/last and cross-slice tests asserting PNG, markdown, QA, and JSON IDs all map exactly.

## High Priority

### H1 — The plan invents unfrozen thresholds and changes “MB” to “MiB”

- **Path/section:** `phase-01:74-82`; `phase-03:68-101`; `phase-05:57-59,129-146`.
- **Evidence:** The six approved defaults specify dynamic host headroom and a `>200 MB` policy. Phase 1 adds an unapproved “at least 6 GB” reserve; Phase 3 adds 50/200 MB bands, `>200 MiB`, 4–8/2–4/1–2 page ranges, and 250/300 DPI defaults. “Fixed slices” is therefore left as a range rather than a frozen size.
- **Impact:** Boundary behavior is non-deterministic and can silently change the user's approved threshold (200,000,000 bytes versus 200×2²⁰). Operators cannot reproduce a checkpoint/policy fingerprint.
- **Fix:** Obtain/freeze the exact byte threshold, reserve formula, minimum worker cap, slice sizes, and DPI table before coding. Add exact boundary tests (199/200/201 MB, page/pixel limits) and include every value in the policy fingerprint.

### H2 — “Bounded memory” is not an acceptance contract yet

- **Path/section:** `plan.md:27-31,81-92`; `phase-01:74-82,158-165`; `phase-05:80-83,129-136,162-169`.
- **Evidence:** `MemoryMax` only bounds the worker cgroup; the available-memory calculation can race with other processes, and no numeric successful-run headroom/peak criterion is defined. Phase 5 permits the >200 MB gate to be “explicitly not verified” (`phase-05:129-135`) while still calling the phase a release gate.
- **Impact:** An OOM-killed process can trivially satisfy “peak below cap,” and an unmeasured large-file path can ship despite the feature's primary safety claim. Host-wide swap growth is also not equivalent to the worker's `memory.swap.*` counters.
- **Fix:** Define the measured invariant (cgroup `memory.peak`, `memory.events`, `memory.swap.current/peak`, effective ancestor limits, and success/failure semantics), require a real large-page and >200 MB canary before release, and reserve “not run” as **release blocked**, not a passing condition. Clarify that host reserve is best-effort unless a global lock/parent cgroup enforces it.

### H3 — Atomic-write promise omits existing authoritative JSON writers

- **Path/section:** `phase-01:58,84-103`; `phase-04:57-71`; `phase-05:89-105`.
- **Evidence:** The plan says all persisted JSON is temp+fsync+rename, but its inventory omits `prepare_native_workspace.sh`'s direct manifest redirect (`:148-190`), fast-cache redirect (`:120-128`), `step4_quality_report.py`'s `.write_text()` sidecar (`:218-227`), and `lib/cache_utils.py`'s non-fsynced fixed `.tmp` writer (`:58-63`).
- **Impact:** A crash can leave a truncated manifest/cache/status file that resume treats as state, or concurrent writers can collide on the fixed temp name. This violates the atomic resume default even if final merge is atomic.
- **Fix:** Scope the invariant to named authoritative files or inventory and convert every writer. Use unique same-directory temp names, flush+`fsync`, atomic replace, and directory fsync; add kill tests for each state file, not only final JSON.

### H4 — Service lifecycle/metrics requirements are internally incompatible unless ordering is specified

- **Path/section:** `phase-02:46-53,92-97,112-116,135-142`; `phase-05:54-56,129-136`.
- **Evidence:** The plan requires foreground wait, `ExitType=cgroup`, cgroup-empty verification, and peak metrics, but also says to collect transient services. On systemd, unloading/collecting a unit before `systemctl show` removes the accounting/status evidence; the report must define when `Result`, `MemoryPeak`, swap counters, and descendant state are sampled. The local research also verified `systemd-run --wait` cannot be combined with `--scope` (research report:51-52), so the service-vs-scope choreography is not interchangeable.
- **Impact:** Implementations can either lose metrics or return before a descendant is gone, while tests still pass against a short-lived `/bin/true`.
- **Fix:** Specify a state machine: start service without auto-collect, wait for inactive/timeout, sample `Result`/`memory.events`/metrics and verify cgroup membership/emptiness, then stop/collect. Add a descendant-sleeps test and assert metrics remain queryable before unload. Probe parent/effective cgroup limits as well.

### H5 — Cgroup containment probe cannot prove a model-launched sibling unit is contained

- **Path/section:** `phase-02:92-97,125-133,184-190`.
- **Evidence:** The only proposed proof is a child reading `/proc/self/cgroup`. A process with access to the user systemd bus can launch a sibling transient unit; the probe remains in the original unit while escaped work continues elsewhere. The current command also uses `--dangerously-skip-permissions` (`run-folder.sh:150-157`).
- **Impact:** “No descendant remains” and “no agy outside a verified service” are stronger than this observation can establish.
- **Fix:** Either constrain the service (no user-manager/bus access, explicit sandbox properties, and a command policy that cannot spawn units) or narrow the claim to inherited descendants and add an escape-attempt test. Verify no job-owned sibling units remain before advancing.

### H6 — Streaming merge still has an unbounded public field

- **Path/section:** `phase-04:38-40,57-65,122-130,180-187`.
- **Evidence:** The existing merge builds `split_level`, `chunk_level`, `full_parts`, and then `"full_markdown": "\n\n".join(full_parts)` (`step3_merge.py:188-224`). The public ADE schema requires `top_level.full_markdown`; merely avoiding a list of raw pages does not bound that single string (and the schema duplicates page/chunk/grounding data).
- **Impact:** Large documents can still hit the cgroup cap during merge, or the implementation may change the published schema to achieve bounded memory.
- **Fix:** Specify a streaming JSON serializer/spool/two-pass byte-offset strategy that emits `full_markdown` without retaining the full value, while preserving all existing top-level keys. Add a large-output RSS/cgroup test and a golden schema test.

### H7 — Phase 4 contradicts itself about canonical page immutability

- **Path/section:** `phase-04:54-56,91-95,122-132`.
- **Evidence:** It says “The canonical page store is immutable after promotion,” then says a repair “replaces the canonical page atomically.”
- **Impact:** Resume, backup retention, and source/policy validation can disagree about which version is authoritative; a repair can overwrite a page that a completed slice status still references.
- **Fix:** Define immutable identity versus replaceable content explicitly: version each page/checkpoint, atomically promote a new version, update status in one transaction-like sequence, and test an interruption between page replacement and status commit.

## Medium Priority / Acceptance Gaps

### M1 — Phase ordering makes Phase 2's real canary unable to prove the final design

- **Path/section:** `phase-02:135-142,167-171,184-190`; `phase-03:14-19,128-147`.
- **Issue:** Phase 2 asks for a real two-file canary and one-slice lifecycle before Phase 3 creates slice rendering/metadata-only preparation. It can only exercise the old whole-file path or a test double.
- **Fix:** Keep Phase 2's gate to resource-wrapper probes; move the real per-slice agy canary to Phase 3/5 after the slice contract exists.

### M2 — Important concurrency/fault boundaries are not in the acceptance matrix

- **Path/section:** `phase-02:110-121`; `phase-04:109-120`; `phase-05:98-105,129-137`.
- **Missing tests:** two different folders racing; stale unit name after a crashed run; source mutation during a slice (not only between runs); interruption between individual page promotion and status commit; and a model/tool attempt to write outside the slice root.
- **Fix:** Add explicit fault-injection tests for each boundary and make unit names per-attempt/ownership-checked so an old unit cannot be reused or killed accidentally.

### M3 — Log/resource bounds and external-service side effects are unspecified

- **Path/section:** `phase-02:52,75-76,192-199`; `phase-05:44-67`.
- **Issue:** “Bounded stdout/stderr” is not a byte limit, and transient services normally route output to journald. A model can emit document text, filling persistent logs or leaking PII despite “no full prompts.” Model-call/quota cancellation and retry idempotency are also not defined.
- **Fix:** Route output to a private bounded sink (or explicitly discard and retain a capped summary), test truncation/secret redaction, and specify cancellation/backoff/quota behavior.

### M4 — Bare source references are not grep-verifiable

- **Path/section:** `plan.md:56-58`, `phase-03:24-27`, `phase-04:23-27`.
- **Issue:** Several references omit `skill/pdf-vision-parser/scripts/`, although the symbols do exist there. This is not a behavior bug, but it makes the plan's required source evidence easy to misread and contributed to the missing-file check.
- **Fix:** Use repository-relative paths consistently, e.g. `skill/pdf-vision-parser/scripts/step3_merge.py:181-243`.

## Edge Cases Found by Scout

- Existing public page numbering is zero-based markdown/ADE versus one-based rendered PNG/source ranges.
- Current `agy` shim has its own uncapped fallback (`/home/dung/.local/bin/agy:16-19`), so hardening only `run-folder.sh` does not establish a global “no uncapped path” claim.
- `find ... | sort` in the current launcher is not NUL-safe (`run-folder.sh:118-120`); the planned Python enumerator must own all enumeration before the shell launcher is reduced.
- Existing merge duplicates large content structures; a “streaming” label alone does not guarantee bounded RSS.

## Positive Observations

- The six defaults are explicitly listed in `plan.md:65-77`, and most phases carry source/policy fingerprints through resume decisions.
- The plan correctly identifies direct final JSON writes, whole-directory retries, Docling PDF routing, and fail-open cgroup behavior as existing defects.
- Atomic final-path replacement, exact failed-page sets, root-confined cleanup, and a three-state pass/fail/not-run report are good foundations once the contracts above are frozen.

## Recommended Actions (priority order)

1. Resolve C1–C3 and C5 before implementation: enforce one safe PDF entry, add a host-wide concurrency boundary, narrow model filesystem access, and freeze page-ID mapping.
2. Freeze all numeric policy values/units and define measurable cgroup/merge acceptance (H1, H2, H6).
3. Preserve or explicitly version the PDF parser CLI contract (C4), then inventory every authoritative JSON writer (H3).
4. Specify service lifecycle/escape behavior and add the missing fault/concurrency tests (H4, H5, M1, M2).

## Metrics

- Type coverage: not applicable (plan-only review).
- Test coverage: not measured; reviewed planned tests and existing test call sites.
- Lint/build: not run; no source edits were made.

## Unresolved Questions

- Is the safe-cgroup guarantee intended for only `run-folder.sh`, or for direct `/pdf-convert` invocations too? The current plan says both in different sections.
- Should the six defaults include fixed numeric slice/reserve values, or must those remain operator-configurable?
- Is release allowed with the >200 MB gate marked “not verified”? For a safety feature, the report recommends no.

