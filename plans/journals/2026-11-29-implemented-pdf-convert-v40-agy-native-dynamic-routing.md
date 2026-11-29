---
title: Implemented pdf-convert v4.0 agy-native dynamic routing
date: 2026-11-29
summary: "Completed all 5 phases of pdf-convert v4.0: removed Vertex AI/agy.real -p, benchmarked Neon/Hydrogen efforts, added dynamic model_selector, per-page CV page_router, O(1) agy_batch_cli + agy_pdf_workflow, and verified live multi-book execution."
---

# Implemented pdf-convert v4.0 agy-native dynamic routing

## What happened
- Executed Phases 1-5 of `plans/261129-0337-pdf-convert-agy-native-dynamic-routing/plan.md`.
- Phase 1 empirically captured `swarm(action="models", all=True)` live schema (27 slugs + `quota_remaining`/`quota_resets`), proved `run_workflow` rejects exact slugs (`pro` took 255.9s/page), and benchmarked 5 LandingAI ground-truth pages across Neon Low/Medium/High and Hydrogen Low/Medium (`plans/reports/261129-agy-model-effort-benchmark.md`).
- Phase 2 deleted `vertex_gate_vision.py` and `batch_runner.py`, stripped `PDF_VERTEX_*`, and verified 0 executable external-API or `agy.real` references.
- Phases 3-4 built `lib/model_selector.py`, `lib/page_router.py`, `agy_batch_cli.py`, and `agy_pdf_workflow.py` with homogeneous slicing, 150 DPI digital fast-path, QA escalation, and immediate `O(1)` PNG/split deletion.
- Phase 5 upgraded `SKILL.md` to v4.0.0 (`196 passed, 1 skipped`; `quick_validate` valid; `lint_cruft --routing` 0/0/0; `evals.json` 7 cases valid) and passed live 3-book multi-part verification inside `agy` (`01-mixed-4p.json` 4/4p 26 tableCells, `02-bctc-1p.json` 1/1p 65 tableCells, `03_corrupt.pdf` isolated, `temp_bytes == 0`, 100% skip on re-run).

## Decision
- Locked empirical effort defaults: `heavy_vision` = `medium` (resolves dynamically to `gemini-4-neon-medium`, 46.4s/p vs 132.4s/p for High with matching accuracy) and `fast_vision` = `low` (resolves dynamically to `gemini-4-hydrogen-low`, 17.7s/p).
- Primary batch engine uses recycled short-lived micro-workers pinned to live discovered slugs + `agy_batch_cli.py`, with `--no-swarm` (`agy_pdf_workflow.py`) kept as a lightweight option.

## Next steps
- Commit and push v4.0.0 when authorized by owner.

> Historical work record — not durable authority. Prefer docs/specs/ADRs for current decisions.
