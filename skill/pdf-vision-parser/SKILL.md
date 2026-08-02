---
name: pdf-vision-parser
description: Convert PDFs to ADE JSON through a sequential, cgroup-bounded agy vision pipeline.
---

# PDF Vision Parser — safe agy runtime

This skill converts PDF pages to Visually Grounded Markdown and ADE JSON. The
safe runtime is PDF-only and is controlled by the repository launcher; a model
must never orchestrate a whole document inside one conversation.

## Canonical entry points

```bash
bash run-folder.sh --file "/absolute/path/book.pdf"
bash run-folder.sh --folder "/absolute/path/folder"
bash run-folder.sh --folder "/absolute/path/folder" --dry-run
```

`--dry-run` still verifies systemd/cgroup/sandbox prerequisites and scans PDF
metadata under the capped supervisor, but it launches no agy process and writes
no final artifact. Its JSON says `executes_conversion: false`; exit 1 means at
least one file is blocked by a frozen limit.

The current agy CLI has no verifiable pre-dispatch registration API, so
`install/install.sh` deliberately keeps `/pdf-convert` unexposed. A Markdown
workflow is not a process, memory, or filesystem boundary. The installer
removes only this repo's workflow symlink and requires the external commands
above; it never treats an executable returning zero as proof of a hook.

DOCX/PPTX/EPUB/HTML/image scripts remain legacy direct tools outside this safe
PDF contract. The safe supervisor rejects them with
`NON_PDF_UNSUPPORTED_IN_SAFE_BATCH`; it never falls back to an uncapped route.

## Enforced lifecycle

```text
bounded supervisor service
  -> one immutable PDF snapshot
  -> metadata-only prepare (no Docling PDF runtime)
  -> for each fixed page slice, sequentially:
       bounded render service
       fresh agy.real vision service (no conversation resume)
       bounded QA service
       atomic page promotion
       delete that slice's PNG, prompt, log, and ephemeral agy HOME
  -> bounded streaming merge service
  -> atomic JSON + provenance commit
  -> cleanup, then next PDF
```

The next slice/file cannot start until the current transient service has
terminated, its cgroup is empty, and the Linux child-subreaper has rejected and
reaped any surviving fork, `setsid`, or double-fork descendant. Owner slices
use flat hashed names and are stopped after the service, so systemd does not
retain a nested hierarchy between files. `--continue`, `-c`, and
`--conversation` are forbidden. Logs, prompts, images, outputs, tasks, runtime,
memory, swap, and retries all have finite ceilings. Each slice gets a new HOME
and token copy; agy state is never reused as conversation context. Missing
systemd/cgroup/XDG isolation is a hard stop; there is no uncapped fallback or
`/tmp` fallback.

## Frozen safety limits

- Normal/medium/extreme slices: 4/2/1 pages at 300/250/200 DPI.
- A file is “over 200 MB” only when size is `> 200,000,000` bytes. It starts at
  200 DPI; an oversized page drops to 150 DPI, then one-page mode. If it still
  exceeds 20,000,000 decoded pixels/page or the disk/context budget, checkpoint
  and fail that file before allocating the pixmap.
- Maximum decoded pixels: 20,000,000/page and 40,000,000/slice.
- Maximum prompt: 64 KiB UTF-8; encoded PNGs: 32 MiB/slice; model output:
  32 MiB/slice; visual estimate: 64,000 tokens when telemetry exists.
- Merge input is capped at 256 MiB and at most 1,000,000 grounding/chunk
  elements; the JSON writer streams one page at a time and rejects larger
  retained page stores before merge.
- Metadata, resume, and merge ledgers refuse more than 1,024 source pages. The
  effective launch limit is lower when the selected slice profile needs more
  than 256 fresh sessions.
- Session launches: 3/slice, 256/file, 10,000/batch. Runtime: 3h vision,
  6h/file, 72h/batch. A reserved/failed/fallback launch still counts. One
  durable active-batch ledger records the canonical invocation, ordered queue,
  source content hashes, launches, and deadline. Restarting the exact folder
  or file target resumes that pinned queue: touching a source is harmless,
  newly added PDFs are ignored, and a changed/deleted source or different
  target fails closed instead of resetting the budget.
- A fresh agy HOME is capped at 256 entries and 64 MiB. The completion ledger
  retains metadata only (at most 1,000 entries/64 MiB); the folder queue is
  capped at 10,000 PDFs.
- Every service uses finite `MemoryHigh`, `MemoryMax`, `MemorySwapMax=0`,
  `TasksMax`, and `RuntimeMaxSec`. The supervisor is capped at 1 GiB and shares
  an aggregate owner slice with workers.
- Free disk after the worst permitted write must retain at least 5 GiB and the
  calculated recovery reserve. Low disk stops before render/merge.

Defaults target a 16 GiB host but are calculated from current `MemTotal`,
`MemAvailable`, and ancestor cgroup headroom. A nominally larger machine does
not bypass the calculation.

For a `> 200,000,000`-byte PDF, preparation is metadata-only and starts at
200 DPI. An oversized page may use 150 DPI, then one-page slices; a page that
still exceeds the pixel budget is rejected before pixmap allocation. If the
resulting one-page profile needs more than 256 fresh agy sessions (for example,
the measured 449-page/275 MB sample needs 449), the worker stops before any agy
launch and tells the operator to split the PDF into smaller inputs. This is a
deliberate fail-closed limit, not a reason to raise memory or reuse a session.

## Per-slice ADE contract

The fresh agy process reads only `ade_prompt_vision.txt` plus that slice's
render manifest/PNGs and may write only its slice Markdown/log directory.
Source PDF, repo, checkpoint state, final output, and user systemd bus are
inaccessible to it.

For source page `N` (1-based), output is `page_(N-1).md` (zero-based). Its first
line binds the exact rendered file and hash:

```text
<!-- VISION_SOURCE: <absolute-png-path> sha256=<64-lowercase-hex> -->
```

Use normalized `[left, top, right, bottom]` coordinates in `[0,1]`, zero-based
sequential anchor IDs, HTML tables with IDs on every table/cell, and detailed
ontology elements for figures/logos/codes/seals/marginalia. Never summarize,
invent text, use Markdown tables, dump Docling text, or force-accept a HARD QA
failure. A verified blank page still needs its render binding and explicit blank
marker.

## QA, output, and recovery

`step2.75_qa_sweep.py` writes an atomic JSON report with exact missing/HARD/SOFT
pages. HARD issues retry only that slice, at most three fresh sessions. SOFT
issues reject by default; `PDF_SOFT_QA_POLICY=allow-with-warning` is explicit
and recorded in provenance.

`step3_merge.py` streams canonical pages into same-directory temporary JSON,
validates full JSON grammar without loading the artifact, fsyncs, atomically renames it, and writes
`<output>.provenance.json` last as the commit marker. Public JSON never contains
`VISION_SOURCE` paths/hashes. A nonempty JSON without a matching provenance hash
and complete resource evidence for `prepare`, `render`, `vision`, `qa`, and
`merge` is not success. A crash marks an abandoned running checkpoint as
`aborted`; rerunning the exact command resumes only verified pages.

Success removes the snapshot, canonical pages, PNGs, and slice workspaces.
Failure keeps a private bounded checkpoint and source snapshot for resume.
Folder mode records a terminal content/model failure and advances only after
cleanup; safety-invariant failures abort the batch. Any nonzero batch result
means at least one PDF did not complete.

## Runtime configuration

- `PDF_OUTPUT_DIR`: absolute private directory; default
  `<invocation-cwd>/pdf-convert-output`.
- `PDF_STATE_ROOT`: absolute override; otherwise
  `$XDG_STATE_HOME/pdf-convert` or `~/.local/state/pdf-convert`.
- `XDG_RUNTIME_DIR`: required and must resolve to the canonical systemd user
  runtime (`/run/user/<uid>`). Alternate roots and symlinked lock files are
  rejected so every invocation shares one user-wide kernel lock.
- `PDF_AGY_BIN`: exact real binary, default `~/.local/bin/agy.real`; the
  fail-open `agy` shim is rejected.
- `PDF_MODEL`: default `gemini-3.1-pro-high`; `PDF_FALLBACK` is optional.
- `PDF_SOFT_QA_POLICY`: `reject` (default) or `allow-with-warning`.
- `PDF_AGGREGATE_MEMORY_MAX`: optional operator cap in bytes. It may lower the
  host-derived aggregate cap, never raise it; once the supervisor freezes the
  value, every child stage must fit it and current host/ancestor headroom is
  rechecked before launch.

To inspect or reclaim retained failed checkpoints, use the same launcher while
the global lock is held:

```bash
bash run-folder.sh prune --dry-run
bash run-folder.sh prune --yes
```

Do not lower memory/pixel/disk/sandbox limits to make a failed run continue.
Fix the prerequisite, free disk, or resume the checkpoint with the same policy.
