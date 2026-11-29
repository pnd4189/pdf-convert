---
phase: 5
title: "Phase 5: Unified Skill Interface, Tests and Live Verification"
status: completed
priority: P1
effort: "1.5h"
dependencies: [4]
---

# Phase 5: Unified Skill Interface, Tests and Live Verification

## Context Links
- Plan overview: [plan.md](./plan.md)
- Skill files to update:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/SKILL.md`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/references/safety-and-batch.md`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/evals/evals.json`
- Global symlink: `~/.gemini/config/skills/pdf-convert -> /home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert`

## Overview
Unify the entire user-facing `/pdf-convert` skill (bump to `v4.0.0`) around one clean command surface with intuitive flags (`--folder`, `--file`, `--recursive`, `--all-neon`, `--max-pages`, `--max-books`, `--export-v2`, `--dry-run`, `--status`), pass every automated unit test and `ak-skill-creator` validator, and prove live end-to-end execution inside `agy` on a multi-book test folder (split+stitched book + single book + corrupt PDF + zero leftover temp disk + 100% resume skip).

## Key Insights
- Keeping `SKILL.md` lean (`< 200` lines) with progressive disclosure to `references/ade-contract.md` and `references/safety-and-batch.md` keeps context cost low and satisfies `ak-skill-creator` routing lint checks (`high=0 medium=0 low=0`).
- `SKILL.md` must explicitly authorize live model catalog inspection (`swarm(action="models", all=True)` when using dynamic catalog discovery) AND explicitly remind the user if their active `agy` session is on `XHigh` when launching a large batch so quota is never wasted silently.

## Requirements
- [x] Update `SKILL.md` to `v4.0.0`:
  - Single unified `/pdf-convert` workflow for small files, 800+ page books, and 50–100 book folders inside interactive `agy`.
  - Clear flags table: `--file` / positional path, `--folder`, `--recursive`, `--order`, `--all-neon`, `--max-pages`, `--max-books`, `--export-v2`, `--dry-run`, `--status`, `--retry-failed`.
  - Embed locked Phase 1 effort recommendations (`Neon` + `Hydrogen` presets) and explicit zero-Vertex / zero-external-API / zero-`agy -p` invariants.
  - Explicit step-by-step instructions for invoking `model_selector.py` + `agy_pdf_workflow.py` (`run_workflow` or Phase 1 chosen engine) + `agy_batch_cli.py`.
- [x] Rewrite `references/safety-and-batch.md` to document `agy`-native quota hygiene, dynamic model discovery, `O(1)` slice/part cleanup, FUSE staging, corrupt-PDF isolation, and exact checkpoint resume (zero Vertex references).
- [x] Update `evals/evals.json` with new test prompts covering multi-book folder batching, `--all-neon`, `--dry-run`, and `--status`.
- [x] Verify all automated checks (`pytest`, `bash -n`, `quick_validate.py`, `lint_cruft.py --routing`, `eval_skill.py validate`, zero-leak `grep`).
- [x] Run a **live end-to-end verification inside `agy`** on a miniature multi-book folder containing:
  1. `01_tuvi_4p.pdf` (4 real complex pages from `tap1.pdf`, run with `--max-pages-per-part 2` to prove real split -> homogeneous `fast`/`heavy` routing -> QA -> streaming stitch into 1 unified `01-tuvi-4p.json` + `.ade_v2.json` + `.provenance.json`).
  2. `02_bctc_1p.pdf` (real borderless financial statement + logo + red stamp -> routed automatically to `heavy_vision`).
  3. `03_corrupt.pdf` (invalid bytes -> isolated as failed without stopping Books 1 & 2).
  4. Verify `agy_batch_cli.py status` shows `temp_bytes == 0` (`0.0 MB`), 2 complete, 1 failed isolated.
  5. Re-run the exact same `/pdf-convert` batch command -> verify `100%` skip on Books 1 & 2 with `0` extra model calls!

## Related Code Files
- Modify:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/SKILL.md`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/references/safety-and-batch.md`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/evals/evals.json`

## Implementation Steps
1. **Rewrite `SKILL.md` (v4.0.0)** with clean unified `/pdf-convert` workflow, flags, Phase 1 effort guidance, dynamic live model discovery instructions, and strict zero-Vertex / zero-`agy -p` safety boundaries.
2. **Rewrite `references/safety-and-batch.md`** removing all Vertex sections and documenting `agy_batch_cli.py`, `model_selector.py`, `page_router.py`, `O(1)` temp cleanup, and resume procedures.
3. **Update `evals/evals.json`** to include folder batch + `--status` + `--all-neon` coverage and validate JSON schema.
4. **Run full static + automated verification gate:**
   ```bash
   set -euo pipefail
   VENV="$HOME/.claude/skills/.venv/bin/python3"
   REPO="/home/dung/VIBE_CODING/1. OTHERS/pdf-convert"
   SKILL="$REPO/skill/pdf-convert"
   AK_SC="$HOME/.gemini/antigravity-cli/skills/ak-skill-creator/scripts"

   "$VENV" -m pytest "$SKILL/scripts/tests/" -q
   bash -n "$REPO/run-folder.sh" "$REPO/install/install.sh" "$SKILL/scripts/prepare_native_workspace.sh"
   "$VENV" "$AK_SC/quick_validate.py" "$SKILL"
   "$VENV" "$AK_SC/lint_cruft.py" "$SKILL" --routing
   "$VENV" "$AK_SC/eval_skill.py" validate "$SKILL/evals/evals.json"
   grep -rn "vertex_gate\|vertex-gate\|PDF_VERTEX\|aiplatform\.googleapis\.com\|agy\.real" \
     "$SKILL/scripts/" "$SKILL/SKILL.md" "$SKILL/references/" "$REPO/run-folder.sh" \
     --exclude-dir=tests --exclude-dir=__pycache__ || echo "ZERO_EXTERNAL_API_REFS_OK"
   ```
5. **Execute live `agy`-native multi-book smoke test:**
   - Prepare scratch folder with `01_tuvi_4p.pdf`, `02_bctc_1p.pdf`, `03_corrupt.pdf`.
   - Execute the new `/pdf-convert` workflow live inside `agy` (`--max-pages-per-part 2 --export-v2`).
   - Verify output JSONs (page counts `4` and `1`, continuous rewritten IDs `0-*..3-*`, non-empty `tableCell` boxes, zero `VISION_SOURCE` leakage, valid `.ade_v2.json` and `.provenance.json`).
   - Verify `temp_bytes == 0` across `active-slice/`, `split-work/`, `part-work/`, `stage/`.
   - Run 2nd pass -> verify `0` model calls (`100%` skip on completed books).
   - Clean up temporary scratch test outputs after recording evidence.

## Todo
- [x] Update `SKILL.md` to v4.0.0 with unified `/pdf-convert` flags and dynamic `agy` workflow
- [x] Update `references/safety-and-batch.md` (zero Vertex, full `agy`-native batch hygiene)
- [x] Update and validate `evals/evals.json`
- [x] Pass full `pytest`, `bash -n`, `ak-skill-creator` validators, and zero-external-API grep gate
- [x] Pass live multi-book `agy`-native verification (split+stitch, corrupt isolation, `0 MB` temp disk, 100% resume skip)

## Success Criteria
- `pytest` exits `0` (`0` failed).
- `quick_validate.py` prints `Skill is valid!`, `lint_cruft.py --routing` prints `high=0 medium=0 low=0`, `eval_skill.py validate` prints `"valid": true`.
- Zero executable/doc references to Vertex AI, `vertex-gate`, `aiplatform.googleapis.com`, or `agy.real -p` in active skill files (aside from the explicit prohibition line in `SKILL.md` forbidding headless `agy -p` / external APIs).
- Live multi-book test inside `agy` succeeds 2/2 valid books + 1 isolated corrupt book, `temp_bytes == 0`, and re-run makes `0` model calls.

## Risk Assessment
- **Risk:** Skill frontmatter or `SKILL.md` prose triggers `lint_cruft.py` warnings (e.g., overly long body or ambiguous routing trigger).
  - **Mitigation:** Keep `SKILL.md` concise (`<= 180` lines), move deep operational specs into `references/safety-and-batch.md`, and run `lint_cruft.py --routing` before finishing.

## Security Considerations
- Confirm zero API keys, OAuth tokens, or personal credentials appear anywhere in `git diff`, logs, `SKILL.md`, or test fixtures before offering commit/push.

## Next Steps
- Review `git status` & `git diff` with user; commit and push `v4.0.0` upon user confirmation.
