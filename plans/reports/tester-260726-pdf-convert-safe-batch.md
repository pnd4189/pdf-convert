# PDF-convert safe-batch validation — 2026-07-26

## Decision

The external supervisor path is resource-safe under the tested Linux/systemd
contract: it has no uncapped fallback, processes one file and one slice at a
time, and refuses a limit it cannot prove. The release gate is **partial**, not
a claim of zero OCR/semantic errors: a full 100+ file folder with real agy was
not run, and the measured 275 MB sample is intentionally rejected before agy
because its one-page profile needs more than the frozen per-file session cap.

## Environment

- Python 3.12.3 (venv: `/home/dung/.claude/skills/.venv/bin/python3`)
- PyMuPDF 1.27.2.3 (now pinned in `scripts/requirements.txt`); `pip check` passed
- systemd 255.4, unified cgroup v2
- agy.real 1.1.7 (`/home/dung/.local/bin/agy.real`)
- MemTotal 31,621,256 kB; MemAvailable 24,187,916 kB; host swap exists but
  every conversion service enforces `MemorySwapMax=0`

## Commands and results

| Check | Evidence | Result |
|---|---|---|
| Full repository suite | `/home/dung/.claude/skills/.venv/bin/python3 -m pytest -q` | **126 passed** |
| Syntax/integrity | AST parse of 40 Python files, `bash -n`, `git diff --check`, project-venv `pip check` | **pass** |
| Real resource/sandbox preflight | launcher preflight plus real `resource_service` tests | **pass**; user-manager escape probe denied; cgroup metrics sampled; swap max/current 0 |
| Real orphan recovery | unique transient `sleep 30` service followed by `sweep_orphaned_units`, owner `orphan-check-2fcb947d` | **pass**; non-blocking stop collected the worker and owner slice, zero owned units remained |
| Real agy canary | canonical `bash run-folder.sh --file ...`, root `/tmp/pdfc-canary-subreaper.VLfm5j` | **pass**; output 1,141 bytes, provenance 1,485 bytes, pipeline 4, page 1, stages `prepare/render/vision/qa/merge`, all cgroups empty and metrics sampled, swap current 0, peak 205,168,640 bytes; post-fix exact rerun exited 0, preserved both hashes/mtimes, and left zero flat owner slices |
| Actual >200 MB PDF | `tu_hoa_thuc_chien.pdf` (275,054,463 bytes, 449 pages), roots `/tmp/pdfc-large-final.Lqn59c` and post-fix `/tmp/pdfc-large-dry.i3AfBl` | **safe refusal** before agy: 200 DPI, slice 1, minimum 449 fresh sessions > 256; measured prepare peak 33,480,704 bytes, swap 0, no vision worker/final output, and zero flat owner slices after the fresh dry-run |
| Dry-run small/large | canonical `run-folder.sh --file ... --dry-run`, roots `/tmp/pdfc-dry-check.NCoxsb` and `/tmp/pdfc-large-check.OYACqk` | 206-page file `ready` at 250 DPI/103 sessions; large file `blocked` at 449 sessions; both say `executes_conversion:false`; aggregate cap ~22.5 GB and worker cap ~21.2 GB |
| High operator cap | `PDF_AGGREGATE_MEMORY_MAX=107374182400` dry-run | host-derived cap remained ~22.6 GB; operator value cannot raise the safe cap |
| Extreme page profile | generated 2,000 pt and 3,000 pt PDFs, dry-run | 2,000 pt selects 150 DPI and is ready; 3,000 pt is blocked at 150 DPI before pixmap allocation |
| 120-file lifecycle | 120 real fixture files through transient services, custom lightweight worker, state `/tmp/pdfc-120-state-real-final.eZ80YU` | **pass**; 120 events, 0 overlap markers, 120/120 complete checkpoints. This validates sequencing/cleanup only, not OCR quality |
| Installer state | `$HOME/ANTIGRAVITY/.agent` | scripts and `SKILL.md` resolve to repo; repo workflow symlink absent; foreign workflows are preserved by installer tests |

## Defects found during validation

The strict QA binding exposed a real path bug: the slice manifest pointed one
directory above the active `png/render_manifest.json`. Every safe slice would
therefore fail with “missing expected render manifest binding”. The path was
corrected, a regression test was added, and the real agy canary passed afterward.

The final lifecycle review found three additional correctness gaps. Orphan
recovery stopped stale units but did not explicitly wait for their service and
owner-slice cgroups to become empty; the sweep now waits or fails closed and
rejects a mismatched lease owner. A long source name could construct a
preparation name beyond the 48-character contract; bounded ASCII output/temp
names now use a 12-hex job suffix and stay within the limit. A first hardening
pass accepted only a one-number slice ledger ID even though runtime slice IDs
contain start and end pages; the canonical ledger regex and resume regression
test now match `slice-NNNNN-NNNNN`.

Merge now rejects a canonical page store above 256 MiB or 1,000,000 grounding /
chunk elements before the repeated ADE sections can create an oversized merge.
Resume, QA, merge, prompt, and JSON reads use bounded reads so a file that grows
between `stat` and read cannot turn into an unbounded in-memory string. Merge
also reuses one deterministic `.json.part` path, preventing repeated killed
merge attempts from accumulating giant temporary files; provenance records the
effective soft-QA policy explicitly.

The final independent review reproduced four additional release blockers.
Watchdog filesystem races could let the detached agy process survive without
aggregate output/state monitoring; cleanup now terminates and reaps its entire
process group on every operational exception. Batch launch/time ledgers were
volatile and reset with every owner; one durable active-batch ledger now pins
the invocation and ordered content-hashed queue across owner restarts, while
explicit prune removes abandoned/legacy ledger, lock, and temp entries. Frozen
worker caps now fail before every stage when current host/ancestor headroom
cannot still contain the active cap. The previous merge depth counter accepted
mismatched JSON delimiters, and the skip gate accepted `{}` with a matching
sidecar; a path-aware streaming ADE contract validator now rejects wrong
nesting, duplicate root/metadata keys, empty/mismatched split pages, and
section-count drift before commit and reuse. Duplicate anchor/table/chunk/map
IDs are rejected during QA, merge, and reuse. A systemd-run handoff timeout
now terminates, escalates, and reaps the launcher before unit cleanup.

An alternate private `XDG_RUNTIME_DIR` with symlinked real systemd sockets also
reproduced a second-lock bypass. The launcher now requires canonical
`/run/user/<uid>` and rejects symlinked or non-private lock paths. Orphan cleanup
uses bounded systemctl calls and non-blocking stop before waiting for cgroups.

A later descendant test showed that process-group cleanup alone could miss an
agy child that called `setsid` or double-forked after its parent exited. The
watchdog is now a Linux child subreaper, takes bounded `/proc` snapshots with
PID start-time identity checks, rejects surviving descendants, sends TERM/KILL,
and reaps them before success. Regression tests cover same-group fork and
`setsid`/double-fork paths.

Corrupt runtime ledgers could previously use `NaN`, infinity, a future start
time, or string counters to bypass a deadline or extend a launch budget. File
and batch reservations now validate exact numeric types, finite positive
timestamps, current wall-clock bounds, counter ranges, and the deadline
equation while holding the ledger lock. ADE validation also rejects
non-canonical IDs with leading zeros and oversized semantic string fields.

Hyphenated owner names caused systemd to retain intermediate parent slices
after collected leaf services. New runs use a flat SHA-256-derived slice name;
a post-fix exact rerun left zero such flat slices. Legacy/test parent slices
created during earlier validation remain active with `TasksCurrent=0` and no
worker services. The parent `pdfc.slice` reported 1,842,065,408 bytes, including
1,793,335,296 bytes of file cache and zero anonymous memory; these units were
not stopped without operator approval.

## Gates still not claimed as complete

- No full 100+ **real agy/OCR** folder run was performed; the 120-file run used
  a bounded custom worker to avoid spending 120 model sessions. A production
  sign-off still needs an operator-selected corpus, quota, and time budget.
- The real 275 MB/449-page input was measured and safely rejected before agy;
  its complete conversion was not attempted. Split such inputs into smaller
  PDFs (or otherwise keep the minimum fresh-session count at or below 256).
- agy does not expose verified provider token telemetry in this environment;
  prompt/PNG/output byte, pixel, process, cgroup, and session limits are
  enforced, but provider-side semantic context usage is not directly measured.
- The output watchdog polls aggregate file/byte counts every 100 ms. Kernel
  `LimitFSIZE`, `TasksMax`, the cgroup cap, and the 5 GiB disk reserve remain
  hard backstops, but this is not a filesystem project quota; a hostile native
  writer could briefly overshoot a logical aggregate between polls before its
  process group is killed.
- `batch_supervisor.py` and `safe_pdf_pipeline.py` remain intentionally cohesive
  controllers over 200 lines; they are never injected as a whole-document agy
  prompt. A future maintainability split should preserve the current file
  ownership and contracts.
- The current agy CLI has no verifiable pre-dispatch hook. `/pdf-convert` is
  deliberately unexposed; the claimable safe command is `bash run-folder.sh
  --file/--folder ...`.
- Legacy/test hierarchical `pdfc-*.slice` units from pre-fix validation still
  account for reclaimable page cache despite `TasksCurrent=0`. This does not
  affect the flat naming used by new runs, but cleanup is an operator action.

## Reproduction notes

Use the venv command above, canonical `XDG_RUNTIME_DIR=/run/user/<uid>`, and the
same `PDF_STATE_ROOT`/`PDF_OUTPUT_DIR` for resume. Do not bypass the launcher or
set an uncapped memory fallback. Failed jobs retain a bounded private snapshot
and checkpoint; successful jobs remove slice workspaces before the next file.
