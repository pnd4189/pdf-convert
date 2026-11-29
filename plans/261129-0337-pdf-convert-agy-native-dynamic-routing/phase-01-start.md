---
phase: 1
title: "Phase 1: Live Agy Model Discovery and Effort Benchmark"
status: completed
priority: P1
effort: "1.5h"
dependencies: []
---

# Phase 1: Live Agy Model Discovery and Effort Benchmark

## Context Links
- Plan overview: [plan.md](./plan.md)
- Builtin `agy` docs inspected:
  - `/home/dung/.gemini/antigravity-cli/builtin/skills/run-workflow/SKILL.md`
  - `/home/dung/.gemini/antigravity-cli/builtin/skills/native_swarm/SKILL.md`
- Ground-truth LandingAI benchmark pages (from prior v3.1 benchmark):
  - `/home/dung/.gemini/antigravity-cli/brain/bbcbcf19-aaa9-4d6a-915b-fae9adb4b0d7/scratch/bench/pages/` (`tap1_p42.pdf`, `tap1_p410.pdf`, `tap1_p674.pdf`)
  - `/home/dung/.gemini/antigravity-cli/brain/bbcbcf19-aaa9-4d6a-915b-fae9adb4b0d7/scratch/review/stress_pages/` (`bctc_p5.pdf`, `tap1_p700.pdf`)

## Overview
Eliminate every unverified assumption before writing production code. Probe the real `agy` live model catalog and quota fields, verify how `run_workflow` resolves abstract tier slots (`inherit`, `flash`, `pro`) on this `agy` build, and run a 5-page empirical effort benchmark (`Neon Low/Medium/High` vs `Hydrogen Low/Medium`) against saved LandingAI ground truth.

## Key Insights
- `native_swarm/SKILL.md` documents `swarm(action="models", all=True)` returning live model display names plus `quota_remaining` and `quota_resets`, but its exact JSON schema on this account is not yet observed.
- `run_workflow` offers zero-overhead, single-use disposable `await agent(...)` workers, whereas a long-lived `swarm` accumulates board history (`Preview & Quota Heavy`). Phase 1 settles definitively whether `run_workflow` tiers map cleanly to Hydrogen/Neon or whether recycled micro-workers are needed for exact `(model, effort)` pinning.
- Because `cv_grounding.py` already locks pixel-exact table grids and line boxes via OpenCV, high thinking budgets (`high`/`xhigh`) may burn quota without improving Vietnamese CER or table structure.

## Requirements
- [x] Capture exact live JSON response schema of `agy`'s model list (`names`, `effort` variants, `quota_remaining`, `quota_resets`, `quota_note`) without modifying repo code.
- [x] Empirically test `run_workflow` `model="inherit"` vs `model="flash"` behavior on this `agy` installation to decide **Execution Engine A (`run_workflow` primary)** vs **Execution Engine B (recycled short-lived micro-workers)**.
- [x] Benchmark `Neon (Low / Medium / High)` vs `Hydrogen (Low / Medium)` on 5 real hard/mixed pages (`tap1_p42`, `tap1_p410`, `tap1_p674`, `bctc_p5`, `tap1_p700`) measuring Vietnamese CER, HTML `rowspan`/`colspan` cell count fidelity, `<:: ... : figure/logo/attestation ::>` recall, wall-clock seconds/page, and observed quota impact.
- [x] Persist all measured evidence and the locked policy decision in a durable report under `plans/reports/`.

## Related Code Files
- Create: `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/261129-agy-model-effort-benchmark.md`
- Read-only inputs:
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/prepare_slice_job.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/step2.75_qa_sweep.py`
  - `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/skill/pdf-convert/scripts/step3_merge.py`

## Implementation Steps
1. **Verify live model catalog:** Inside the active `agy` session (explicitly requested by user via `/ak-cook`), inspect the live model list (`swarm(action="models", all=True)` or active `agy` catalog surface) and record exact JSON structure, model families (`Hydrogen`, `Neon`, `Carbon`, `Argon`, Claude), effort variants, and quota fields. Redact nothing sensitive (no secrets are returned, only model names and quota percentages/reset times).
2. **Verify `run_workflow` tier mapping:** Run a tiny 1-page probe via `run_workflow` comparing `model="inherit"` and `model="flash"` on a clean text page (`tap1_p42` or synthetic) to confirm whether `model="flash"` succeeds on this `agy` build (where legacy `flash` model IDs no longer exist) and check observable latency/quota delta.
3. **Prepare the 5-page benchmark workspace:** Run `prepare_slice_job.py` (0 LLM cost) on the 5 ground-truth PDFs (`tap1_p42`, `tap1_p410`, `tap1_p674`, `bctc_p5`, `tap1_p700`) so every model/effort candidate receives the exact same PNGs and CV spatial scaffolds.
4. **Run controlled effort & model matrix:** Run the 5 pages through:
   - `Neon Low`, `Neon Medium`, `Neon High` (on all 5 pages)
   - `Hydrogen Low`, `Hydrogen Medium` (on `tap1_p42`, `tap1_p410`, `bctc_p5`)
   Evaluate every run through `step2.75_qa_sweep.py` and `step3_merge.py`, and score against saved LandingAI reference JSONs (CER, exact table cell count, merged cell spans, visual ontology recall, seconds/page).
5. **Lock defaults & write benchmark report:** Record raw numbers, chosen `heavy_vision` default effort, chosen `fast_vision` default effort, and chosen orchestration engine (Path A `run_workflow` vs Path B recycled micro-worker) in `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/261129-agy-model-effort-benchmark.md`.

## Todo
- [x] Capture live `agy` model catalog schema & quota fields
- [x] Probe `run_workflow` `model="flash"` vs `model="inherit"` on current `agy` build
- [x] Prepare deterministic PNG + CV scaffolds for the 5 benchmark pages
- [x] Run and score `Neon (Low/Medium/High)` vs `Hydrogen (Low/Medium)` benchmark matrix
- [x] Publish `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/261129-agy-model-effort-benchmark.md` with locked defaults

## Success Criteria
- Report file `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert/plans/reports/261129-agy-model-effort-benchmark.md` exists and contains:
  1. Verified live catalog field schema (zero assumptions).
  2. Verified `run_workflow` tier probe result + explicit Path A vs Path B selection.
  3. Complete quantitative comparison table (CER, table cells, ontology recall, latency) across all tested model/effort pairs.
  4. Locked default effort presets for `heavy_vision` and `fast_vision`.

## Risk Assessment
- **Risk:** `swarm(action="models", all=True)` may reject calls until a swarm is initialized, or `run_workflow` `model="flash"` may fail if `agy` deprecated the alias.
  - **Mitigation:** Test both explicitly in Steps 1–2; if a surprise blocks Path A, stop and confirm Path B (recycled micro-workers) before Phase 4.
- **Risk:** Running 5 pages × 5 configs = 25 page calls consumes a noticeable slice of a 5h AI Pro quota window.
  - **Mitigation:** Limit `Hydrogen` test to 3 representative pages (1 prose+table, 1 12-palace table, 1 BCTC) and `Neon` to 5 pages (total <= 18 single-page calls).

## Security Considerations
- Never log or persist OAuth tokens (`~/.gemini/antigravity-cli/antigravity-oauth-token`) or CSRF tokens in the benchmark report.
- Zero calls to `vertex-gate` (`127.0.0.1:8795`) or `aiplatform.googleapis.com`.

## Next Steps
- Feed the verified catalog schema into Phase 3 (`lib/model_selector.py`) and the chosen orchestration engine + effort defaults into Phases 4 and 5.
