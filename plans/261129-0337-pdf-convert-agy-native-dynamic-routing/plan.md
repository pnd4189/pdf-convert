---
title: "PDF Convert v4.0 — Agy-Native Dynamic Routing & O(1) Batch Pipeline"
description: "Rebuild /pdf-convert to run 100% inside interactive agy on Google AI Pro/Ultra quota with live model discovery, per-page OpenCV routing, benchmarked effort presets, and O(1) RAM/disk multi-book batching."
status: completed
priority: P1
effort: 10h
branch: master
tags: [feature, refactor, infra]
blockedBy: []
blocks: []
created: 2026-11-29
---

# PDF Convert v4.0 — Agy-Native Dynamic Routing & O(1) Batch Pipeline

## Overview

Rebuild `/pdf-convert` in `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert` so **100% of vision, OCR, and ADE conversion runs natively inside interactive `agy` on the Google AI Pro / AI Ultra quota pool** — permanently removing Vertex AI (`vertex-gate`), external API keys, and headless `agy -p`. The skill discovers live available `agy` models and quotas at runtime (zero hardcoded model IDs), routes easy clean-text pages to `fast_vision` (currently Hydrogen) and complex table/diagram/scan pages to `heavy_vision` (currently Neon) using free OpenCV scaffolds, enforces empirically benchmarked effort presets, and processes both 800+ page PDFs and 50–100 book folders with `O(1)` RAM/disk hygiene and exact per-page resume.

## Goals

| # | Goal | Priority |
|---|---|---|
| 1 | Zero external APIs (0% Vertex AI, 0% Gemini API keys, 0% headless `agy -p`); 100% `agy` Google AI Pro/Ultra quota pool | P1 |
| 2 | Future-proof runtime model discovery (`heavy_vision` / `fast_vision`) resilient to model renames, new Gemini releases, and depleted quotas | P1 |
| 3 | Empirically verified optimal effort presets (`low`/`medium`/`high`) + per-page OpenCV complexity routing with QA escalation | P1 |
| 4 | Unified `/pdf-convert` command supporting 800+ page auto-split/stitch and 50–100 book folders with `0 MB` leftover temp files and exact per-page resume | P1 |

## Phases

| # | Phase | Effort | Status |
|---|---|---|---|
| 1 | [Live Agy Model Discovery and Effort Benchmark](./phase-01-start.md) | 1.5h | Completed |
| 2 | [Remove Vertex and Harden Local Core](./phase-02-remove-vertex-and-harden-local-core.md) | 1.5h | Completed |
| 3 | [Dynamic Model Selector and Per-Page CV Router](./phase-03-dynamic-model-selector-and-per-page-cv-router.md) | 2.5h | Completed |
| 4 | [Agy-Native Batch Orchestrator and Disk Hygiene](./phase-04-agy-native-batch-orchestrator-and-disk-hygiene.md) | 3.0h | Completed |
| 5 | [Unified Skill Interface, Tests and Live Verification](./phase-05-unified-skill-interface-tests-and-live-verification.md) | 1.5h | Completed |

## Architecture & Extension Trace

```mermaid
flowchart TD
    CMD["/pdf-convert (--file / --folder / --all-neon / --max-pages / --status)"] --> DISC["Live agy catalog discovery + model_selector.py (0 hardcoded IDs)"]
    DISC --> CLI["agy_batch_cli.py plan -> next-slice (1-4p PNG + cv_grounding.py + page_router.py)"]
    CLI -->|"Clean prose slice"| FAST["agy fast_vision worker (Hydrogen, low)"]
    CLI -->|"Tables / diagrams / scans / QA retry"| HEAVY["agy heavy_vision worker (Neon, benchmarked effort)"]
    FAST --> COMMIT["agy_batch_cli.py commit-slice (QA sweep -> checkpoint -> DELETE slice PNGs)"]
    HEAVY --> COMMIT
    COMMIT -->|"Book complete >=95%"| STITCH["part_stitcher.py streaming merge -> 1 book.json -> DELETE split/part temps"]
    COMMIT -->|"Quota / --max-pages reached"| PAUSE["Clean checkpoint pause -> re-run same command to resume"]
```

- **Extension trace (next credible variant: new Gemini 4.5 / 5 generation or Claude vision fallback when Gemini quota is exhausted):** The stable contract is `ModelSelector.resolve(live_catalog, policy) -> ResolvedModels(heavy, fast, fallback)` in `lib/model_selector.py`. Only its ranked capability rules change; `page_router.py`, `agy_batch_cli.py`, `part_stitcher.py`, `step2.75_qa_sweep.py`, and `step3_merge.py` stay untouched. Proved via Phase 3 unit tests simulating renamed/future models and zero-quota pools.

## Key Dependencies

- Python venv: `$HOME/.claude/skills/.venv/bin/python3` (`PyMuPDF`, `OpenCV`, `RapidOCR`, `Pillow`, `pypdf`, `pytest`).
- Local `agy` runtime constraints: `~/.local/bin/agy` strictly prohibits headless `agy -p` (`exit 126`); all AI execution stays inside the user's interactive `agy` session.
- Saved ground-truth benchmark pages in conversation scratch (`tap1_p42`, `tap1_p410`, `tap1_p674`, `bctc_p5`, `tap1_p700`) for Phase 1 effort benchmarking.

## Success Criteria

- [x] `grep` across executable `skill/pdf-convert/scripts/` finds `0` references to `vertex-gate`, `vertex_gate_vision`, `aiplatform.googleapis.com`, or `agy.real`.
- [x] Phase 1 live catalog probe and 5-page effort benchmark report published and baked into default policy.
- [x] `pytest` (including `model_selector`, `page_router`, `agy_batch_cli`, `part_stitcher`) and all 3 `ak-skill-creator` validators pass with `0` errors.
- [x] Live multi-book test inside `agy` (split+stitched book + single book + corrupt PDF) emits valid JSONs, leaves `0 bytes` of temporary PNG/split files, and skips `100%` on re-run with `0` model calls.

<!-- slug: pdf-convert-agy-native-dynamic-routing -->
