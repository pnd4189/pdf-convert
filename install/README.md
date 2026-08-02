# /pdf-convert install

**Runtime = Antigravity CLI (`agy`).** Google retired the Gemini CLI (`gemini`
binary errors `IneligibleTierError`), so agy is the only live runtime. agy reads
`.agent/skills` + `.agent/workflows` directly. This installer symlinks the skill
into the Antigravity skills dir so the repo stays the single source of truth —
edit the repo, the runtime sees it immediately.

## Install

```bash
./install/install.sh    # link the skill; keep the unsafe slash workflow unexposed
```

Override the target with `ANTIGRAVITY_SCRIPTS=...` (defaults to
`$HOME/ANTIGRAVITY/.agent/skills/pdf-vision-parser/scripts`). Pre-existing files
at the target paths are renamed `*.bak-<timestamp>` before linking — nothing is
overwritten silently.

The launcher defaults to `$HOME/.claude/skills/.venv/bin/python3`. Install the
declared dependencies into that interpreter before conversion; PyMuPDF is
pinned because its metadata and one-page renderer are part of the safety
boundary:

```bash
$HOME/.claude/skills/.venv/bin/python3 -m pip install -r skill/pdf-vision-parser/scripts/requirements.txt
```

## What gets linked

| Target (runtime)                                        | Source (this repo)                 |
| ------------------------------------------------------- | ---------------------------------- |
| `$ANTIGRAVITY/.agent/skills/pdf-vision-parser/scripts`  | `skill/pdf-vision-parser/scripts/` |
| `$ANTIGRAVITY/.agent/skills/pdf-vision-parser/SKILL.md` | `skill/pdf-vision-parser/SKILL.md` |
| `$ANTIGRAVITY/.agent/workflows/pdf-convert.md` | deliberately unlinked on the current agy CLI |

## Batch conversion

`bash run-folder.sh --folder <folder>` (repo root) is the canonical safe batch
entry. It snapshots and processes one PDF at a time, one bounded slice and one
fresh agy service per slice, and refuses to run when systemd/cgroup limits,
private runtime state, or the exact agy binary cannot be proven. Use
`bash run-folder.sh --file <pdf>` for one file.

Preview without launching agy or writing final output:

```bash
bash run-folder.sh --folder <folder> --dry-run
```

The preview still runs fail-closed resource/sandbox preflight and bounded PDF
metadata inspection. Its JSON explicitly says `executes_conversion: false`;
exit 1 identifies at least one blocked file.

Every slice receives a fresh ephemeral agy `HOME` (maximum 256 entries/64 MiB)
and a copied OAuth token. The previous slice's HOME, prompt, log, PNGs, and
process group are removed only after its cgroup is empty. A 10,000-file queue,
256 launches/file, and 3 launches/slice cap bound controller and model-session
growth. One durable active-batch ledger pins the exact invocation, ordered PDF
queue, content hashes, launch count, and deadline. Rerunning that exact folder
or file resumes the pinned queue; a `touch` does not reset the budget, newly
added files are ignored, and changed/deleted sources fail closed. The
metadata/merge ledger refuses more than 1,024 source pages. `XDG_RUNTIME_DIR` must be the canonical
`/run/user/<uid>` systemd runtime so every invocation shares the same lock.
Successful outputs are accepted only with a matching provenance hash, valid ADE
JSON grammar, the current soft-QA policy, and complete
`prepare`/`render`/`vision`/`qa`/`merge` resource evidence.
The merge retains at most 256 MiB of canonical markdown and 1,000,000
grounding/chunk elements; it streams one page at a time and rejects a larger
page store before writing the final JSON.
`PDF_AGGREGATE_MEMORY_MAX` may lower the host-derived aggregate memory cap but
can never raise it; the supervisor freezes and revalidates that cap for every
child stage.

The current agy CLI does not expose verifiable pre-dispatch registration state.
Therefore every install deliberately leaves `/pdf-convert` unexposed; an
executable probe returning zero is not accepted as proof of enforcement. A
foreign workflow file is never overwritten or removed.

For PDFs larger than 200,000,000 bytes, the supervisor starts at 200 DPI,
reduces to 150 DPI only when the pixel budget requires it, then falls back to a
single page. If that page still exceeds the pixel/disk/context budget, the file
is checkpointed and skipped/failed according to folder policy; it is never sent
through an uncapped path. A large file whose one-page profile needs more than
256 fresh agy sessions is rejected before the first agy launch with an explicit
split instruction (the tested 449-page/275 MB sample takes this path). Split
that input into smaller PDFs and rerun the same command; do not raise memory or
reuse a conversation to bypass the bound.

If a run is interrupted, rerun the exact command to resume the private
checkpoint. To inspect or reclaim old failed checkpoints:

```bash
bash run-folder.sh prune --dry-run
bash run-folder.sh prune --yes
```

If an intentionally abandoned batch blocks a new invocation, inspect it first
and explicitly reclaim it with `--older-than 0 --yes`; this also removes
bounded legacy ledger/lock/temp entries left by an older installation.

## Uninstall

```bash
rm "$HOME/ANTIGRAVITY/.agent/skills/pdf-vision-parser/scripts"   # symlink
rm "$HOME/ANTIGRAVITY/.agent/skills/pdf-vision-parser/SKILL.md"  # symlink
# Remove the workflow only when it resolves to this repo; keep foreign files.
workflow="$HOME/ANTIGRAVITY/.agent/workflows/pdf-convert.md"
target="$(pwd)/skill/pdf-vision-parser/pdf-convert.workflow.md"
if test -L "$workflow" && test "$(readlink -f "$workflow")" = "$(readlink -f "$target")"; then
  unlink "$workflow"
fi
```
